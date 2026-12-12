"""Span records as omniglove's O3 line, written byte for byte as spackler's trace writes them.

    record = Record(name="deliver", kind="producer", trace_id=..., span_id=...,
                    parent=None, service="app", host=host,
                    start_ns=start, end_ns=end, status="ok", reason="delivered",
                    attrs={"bytes": 10})
    line = encode(record)

One line per span, in one canonical form, so one reader serves Go and Python
programs alike:

- keys in the order name, kind, trace_id, span_id, parent_span_id, service,
  host, start, end, duration_ms, status, reason, attrs, events; events only
  when there are any, and no spaces;
- times in UTC with exactly nine fractional digits and Z, so a time is held
  as whole nanoseconds since the epoch, which ``datetime`` cannot hold;
- duration_ms as whole microseconds over 1000, with exactly 3 decimals;
- object keys sorted, recursively, and list order kept;
- numbers as Go's encoding/json writes a float64: a whole value as an
  integer, 'f' form for 1e-6 <= |x| < 1e21, 'e' form otherwise, with the
  exponent's leading zeros dropped; an int outside int64 is written as a
  float, as Go reads it; NaN and Inf refused;
- strings with no HTML escaping, non-ASCII left as UTF-8, and U+2028 and
  U+2029 escaped, as Go escapes them.

spackler's ``trace/testdata/conformance-*.jsonl`` fixes the form; the tests
here read a copy of it.
"""

from __future__ import annotations

import calendar
import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["Event", "Record", "TraceError", "decode", "encode", "format_time", "parse_time"]

_NS = 10**9
_INT64 = 2**63
_SMALLEST_PLAIN = 1e-6
_LARGEST_PLAIN = 1e21
_TIME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(?P<fraction>\d{1,9}))?(?P<zone>Z|[+-]\d{2}:\d{2})$")
# Go escapes these two line separators in a JSON string; Python's json does not.
_SEPARATORS = {ord(chr(0x2028)): "\\u2028", ord(chr(0x2029)): "\\u2029"}
# json.Marshal also escapes these, for HTML; the span line, written with HTML escaping off, does not.
_HTML = {ord("<"): "\\u003c", ord(">"): "\\u003e", ord("&"): "\\u0026"}


class TraceError(ValueError):
    """Raised for a line that is not a span record, or a value with no JSON form."""


@dataclass(frozen=True)
class Event:
    """One moment a span's record carries."""

    name: str
    time_ns: int
    attrs: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class Record:
    """One finished span. parent is None for a root."""

    name: str
    kind: str
    trace_id: str
    span_id: str
    parent: str | None
    service: str
    host: str
    start_ns: int
    end_ns: int
    status: str
    reason: str
    attrs: Mapping[str, object] = field(default_factory=dict)
    events: tuple[Event, ...] = ()


def format_time(ns: int) -> str:
    """Write nanoseconds since the epoch as RFC 3339 in UTC with nine fractional digits."""
    seconds, fraction = divmod(ns, _NS)
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S") + f".{fraction:09d}Z"


def parse_time(text: str) -> int:
    """Read an RFC 3339 time as nanoseconds since the epoch."""
    found = _TIME.match(text)
    if not found:
        message = f"not an RFC 3339 time: {text!r}"
        raise TraceError(message)
    try:
        year, month, day, hour, minute, second = (int(part) for part in found.groups()[:6])
        moment = datetime(year, month, day, hour, minute, second, tzinfo=UTC)
    except ValueError as problem:
        raise TraceError(str(problem)) from None
    seconds = calendar.timegm(moment.utctimetuple())
    zone = found["zone"]
    if zone != "Z":
        sign = -1 if zone[0] == "-" else 1
        seconds -= sign * (int(zone[1:3]) * 3600 + int(zone[4:6]) * 60)
    return seconds * _NS + int((found["fraction"] or "").ljust(9, "0"))


def _duration_ms(start_ns: int, end_ns: int) -> str:
    """Return the span's length in milliseconds, to the microsecond, truncated toward zero as Go does."""
    micros = abs(end_ns - start_ns) // 1000
    sign = "-" if end_ns < start_ns and micros else ""
    return f"{sign}{micros // 1000}.{micros % 1000:03d}"


def _string(text: str, *, html: bool = False) -> str:
    """Write text as Go's encoding/json does, with HTML escaping off unless html is true, as json.Marshal has it."""
    written = json.dumps(text, ensure_ascii=False).translate(_SEPARATORS)
    return written.translate(_HTML) if html else written


def _float(x: float) -> str:
    """Write x as Go's encoding/json writes a float64."""
    if math.isnan(x) or math.isinf(x):
        message = f"{x} has no JSON form"
        raise TraceError(message)
    if x == 0 or _SMALLEST_PLAIN <= abs(x) < _LARGEST_PLAIN:
        plain = format(Decimal(repr(x)), "f")
        return plain.rstrip("0").rstrip(".") if "." in plain else plain
    mantissa, exponent = repr(x).split("e")
    digits = exponent.lstrip("+-").lstrip("0") or "0"
    return f"{mantissa}e{'-' if exponent.startswith('-') else '+'}{digits}"


def _scalar(v: object, *, html: bool) -> str | None:
    """Write null, a bool, a number or a string; None for anything else."""
    match v:
        case None:
            written = "null"
        case bool():
            written = "true" if v else "false"
        case int() if -_INT64 <= v < _INT64:
            written = str(v)
        case int() | float():
            written = _float(float(v))
        case str():
            written = _string(v, html=html)
        case _:
            return None
    return written


def _value(v: object, *, html: bool = False) -> str:
    """Write one canonical JSON value; html escapes <, > and & in strings, as Go's json.Marshal does and the span line does not."""
    written = _scalar(v, html=html)
    if written is not None:
        return written
    match v:
        case list() | tuple():
            return "[" + ",".join(_value(item, html=html) for item in v) + "]"
        case dict():
            return _object(v, html=html)
    message = f"{type(v).__name__} has no JSON form"
    raise TraceError(message)


def _object(attrs: Mapping[str, object], *, html: bool = False) -> str:
    """Write an object with its keys sorted; a key that is not a str is refused, as Go's map[string]any cannot hold one."""
    if not all(isinstance(k, str) for k in attrs):
        message = "an object key is not a string"
        raise TraceError(message)
    return "{" + ",".join(f"{_string(k, html=html)}:{_value(attrs[k], html=html)}" for k in sorted(attrs)) + "}"


def _event(e: Event) -> str:
    """Write one event, its keys in O3's order."""
    return f'{{"name":{_string(e.name)},"time":{_string(format_time(e.time_ns))},"attrs":{_object(e.attrs)}}}'


def encode(r: Record) -> str:
    """Write r as its one canonical line, without the newline."""
    parent = "null" if not r.parent else _string(r.parent)
    head = ",".join(
        f'"{key}":{_string(value)}' for key, value in (("name", r.name), ("kind", r.kind), ("trace_id", r.trace_id), ("span_id", r.span_id))
    )
    where = ",".join(
        f'"{key}":{_string(value)}'
        for key, value in (
            ("service", r.service),
            ("host", r.host),
            ("start", format_time(r.start_ns)),
            ("end", format_time(r.end_ns)),
        )
    )
    tail = f'"duration_ms":{_duration_ms(r.start_ns, r.end_ns)},"status":{_string(r.status)},"reason":{_string(r.reason)}'
    events = f',"events":[{",".join(_event(e) for e in r.events)}]' if r.events else ""
    return f'{{{head},"parent_span_id":{parent},{where},{tail},"attrs":{_object(r.attrs)}{events}}}'


def _attrs(raw: object) -> dict[str, object]:
    """Read an attrs object; absent or null is empty."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        message = "attrs is not an object"
        raise TraceError(message)
    return raw


def _events(raw: object) -> list[dict[str, object]]:
    """Read the events array; absent or null is none, and each event must be an object."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(e, dict) for e in raw):
        message = "events is not an array of objects"
        raise TraceError(message)
    return raw


def _text(fields: Mapping[str, object], key: str) -> str:
    """Read a string field, empty when absent or null; any other type is refused, as Go's Decode refuses it."""
    value = fields.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        message = f"{key} is not a string"
        raise TraceError(message)
    return value


def _refuse_constant(name: str) -> object:
    """Refuse NaN and Infinity, which Python's json reads and JSON does not have."""
    message = f"{name} is not JSON"
    raise TraceError(message)


def decode(line: str | bytes) -> Record:
    """Read one record line. A line with no span_id, or times that are not RFC 3339, is not a record."""
    try:
        fields = json.loads(line, parse_constant=_refuse_constant)
    except ValueError as problem:
        raise TraceError(str(problem)) from None
    if not isinstance(fields, dict) or not fields.get("span_id"):
        message = "not a span record: no span_id"
        raise TraceError(message)
    events = tuple(Event(_text(e, "name"), parse_time(_text(e, "time")), _attrs(e.get("attrs"))) for e in _events(fields.get("events")))
    parent = _text(fields, "parent_span_id")
    return Record(
        name=_text(fields, "name"),
        kind=_text(fields, "kind"),
        trace_id=_text(fields, "trace_id"),
        span_id=_text(fields, "span_id"),
        parent=parent or None,
        service=_text(fields, "service"),
        host=_text(fields, "host"),
        start_ns=parse_time(_text(fields, "start")),
        end_ns=parse_time(_text(fields, "end")),
        status=_text(fields, "status"),
        reason=_text(fields, "reason"),
        attrs=_attrs(fields.get("attrs")),
        events=events,
    )

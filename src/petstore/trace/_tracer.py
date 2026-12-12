"""A tracer that writes each span as its canonical line when it ends, and exports it over OTLP when an endpoint is set."""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol, TypedDict, Unpack
from urllib.parse import unquote, urlsplit

from petstore._dirs import make_directories
from petstore.trace._record import Event, Record, TraceError, decode, encode

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from types import ModuleType

    from petstore.trace._otlp import Exporter

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_CANCELLED = "cancelled"

KIND_INTERNAL = "internal"
KIND_SERVER = "server"
KIND_CLIENT = "client"
KIND_PRODUCER = "producer"
KIND_CONSUMER = "consumer"

# The reason written for a span ended without one, so the gap shows in the record.
UNSTATED = "unstated"

_TRACEPARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}")
# A percent sign not starting an escape, which Go's url.QueryUnescape refuses.
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_EXTRA = "petstore[trace]"


class Writer(Protocol):
    """Where span lines go in place of a file: anything with a binary write."""

    def write(self, _data: bytes, /) -> object:
        """Write data whole."""


def new_trace_id() -> str:
    """Return a new 32-digit trace id."""
    return secrets.token_hex(16)


def new_span_id() -> str:
    """Return a new 16-digit span id."""
    return secrets.token_hex(8)


def parse_traceparent(traceparent: str) -> tuple[str, str] | None:
    """Read a W3C traceparent as its trace id and parent span id; None unless it is version 00 with neither id all zeros."""
    found = _TRACEPARENT.fullmatch(traceparent)
    if not found or not found[1].strip("0") or not found[2].strip("0"):
        return None
    return found[1], found[2]


def _otlp() -> ModuleType:
    """Import the OTLP half, which needs the trace extra."""
    try:
        return importlib.import_module("petstore.trace._otlp")
    except ModuleNotFoundError as missing:
        message = f"OTLP export needs the OpenTelemetry SDK: install {_EXTRA}"
        raise ImportError(message) from missing


def from_otlp(body: bytes) -> list[Record]:
    """Read an OTLP/HTTP protobuf trace export back into records: the inverse of what a Tracer exports."""
    records: list[Record] = _otlp().from_otlp(body)
    return records


def _parse_headers(text: str) -> dict[str, str]:
    """Read the OTLP header list: key=value pairs split by commas, each part percent-decoded with a + kept, as spackler's otlpenv reads it."""
    headers: dict[str, str] = {}
    for pair in text.split(","):
        key, sep, value = pair.partition("=")
        key, value = key.strip(), value.strip()
        if sep and key and not _BAD_ESCAPE.search(key) and not _BAD_ESCAPE.search(value):
            headers[unquote(key)] = unquote(value)
    return headers


def _endpoint_refused(endpoint: str) -> str | None:
    """Say why an endpoint cannot be sent to, as spackler's otlpenv does, or None when it is an http or https URL with a host."""
    try:
        parts = urlsplit(endpoint)
        host = parts.hostname
    except ValueError:
        host = None
        parts = None
    if parts is None or parts.scheme not in {"http", "https"} or not host:
        return f"an OTLP endpoint must be an http or https URL with a host: {endpoint!r}"
    return None


def _settings(getenv: Callable[[str], str | None]) -> tuple[str, dict[str, str]] | None:
    """Return the OTLP endpoint and headers, or None when no endpoint is set."""
    endpoint = getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or ""
    headers = "OTEL_EXPORTER_OTLP_TRACES_HEADERS"
    if not endpoint:
        base = getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or ""
        if not base:
            return None
        endpoint, headers = base.removesuffix("/") + "/v1/traces", "OTEL_EXPORTER_OTLP_HEADERS"
    return endpoint, _parse_headers(getenv(headers) or "")


def _open_append(path: str | os.PathLike[str]) -> BinaryIO:
    """Open path for appending, mode 0600, making its directory."""
    target = Path(path)
    make_directories(target.parent)
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
    return os.fdopen(descriptor, "ab", buffering=0)


def _write(writer: Writer, data: bytes) -> str | None:
    """Write data, returning why it failed, or None."""
    try:
        writer.write(data)
    except (OSError, ValueError) as problem:  # ValueError: the writer was closed
        return str(problem)
    return None


def _encoded(record: Record) -> tuple[str, str | None]:
    """Return the record's line and None, or an empty line and why it has none."""
    try:
        return encode(record), None
    except (ValueError, OverflowError) as problem:  # TraceError, or a time past the year 9999
        return "", str(problem)


class _Output:
    """What spans write through: the writer, the clock, the logger and the exporter."""

    def __init__(self, writer: Writer, now: Callable[[], int], logger: logging.Logger, exporter: Exporter | None, refused: str | None = None) -> None:
        self.now = now
        self.log = logger
        self._writer = writer
        self._exporter = exporter
        self._refused = refused
        self._lock = threading.Lock()

    def write(self, line: bytes) -> None:
        """Append one line; a failed write is logged."""
        with self._lock:
            why = _write(self._writer, line + b"\n")
            if why is not None:
                self.log.error("span not written: %s", why)

    def export(self, record: Record) -> None:
        """Export one record when OTLP is set."""
        if self._exporter is not None:
            self._exporter.add(record)

    def close_exporter(self, timeout: float | None) -> None:
        """Send what the exporter holds, within timeout seconds if given, logging what could not be sent."""
        if self._refused is not None:
            self.log.error("spans not exported: %s", self._refused)
        if self._exporter is None:
            return
        failure = self._exporter.close(timeout)
        if failure:
            self.log.error("spans not exported: %s", failure)


class Span:
    """One timed piece of work, written as a record when it ends. Safe to use from several threads."""

    def __init__(self, output: _Output, start: Record) -> None:
        self._output = output
        self._start = start
        self._events: list[Event] = []
        self._ended = False
        self._lock = threading.Lock()

    @property
    def trace_id(self) -> str:
        """The span's trace id."""
        return self._start.trace_id

    @property
    def span_id(self) -> str:
        """The span's own id."""
        return self._start.span_id

    @property
    def traceparent(self) -> str:
        """The W3C traceparent naming this span as the parent."""
        return f"00-{self._start.trace_id}-{self._start.span_id}-01"

    def event(self, name: str, attrs: Mapping[str, object] | None = None) -> None:
        """Mark a moment on the span, now. attrs hold counts and flags. An event after end is dropped."""
        at = self._output.now()
        with self._lock:
            if not self._ended:
                self._events.append(Event(name, at, dict(attrs or {})))

    def end(self, status: str, reason: str, attrs: Mapping[str, object] | None = None) -> None:
        """Write the span's record with its status, why it stopped, and attrs. Only the first end writes.

        An empty reason is written as UNSTATED with an error line on the logger;
        a span whose attrs have no JSON form is logged and not written.
        """
        end_ns = self._output.now()
        with self._lock:
            if self._ended:
                return
            self._ended = True
            events = tuple(self._events)
        log = self._output.log
        if not reason:
            reason = UNSTATED
            log.error("span ended without a reason: %s", self._start.name)
        start = self._start
        record = Record(
            name=start.name,
            kind=start.kind,
            trace_id=start.trace_id,
            span_id=start.span_id,
            parent=start.parent,
            service=start.service,
            host=start.host,
            start_ns=start.start_ns,
            end_ns=end_ns,
            status=status,
            reason=reason,
            attrs=dict(attrs or {}),
            events=events,
        )
        line, why = _encoded(record)
        if why is not None:
            log.error("span not written: %s: %s", start.name, why)
            return
        self._output.write(line.encode())
        self._output.export(record)


def _is_one_json_line(line: bytes) -> bool:
    """Say whether line is UTF-8 JSON with no line break in it.

    The bytes are read as UTF-8 first, so a byte order mark or UTF-16 is
    refused, as Go's json.Valid refuses them; numbers are left as text, so
    one of any length is accepted.
    """
    if b"\n" in line or b"\r" in line:
        return False
    try:
        json.loads(line.decode("utf-8"), parse_constant=_refuse, parse_int=str, parse_float=str)
    except ValueError, RecursionError:
        return False
    return True


def _refuse(name: str) -> object:
    """Refuse NaN and Infinity, which JSON does not have."""
    raise ValueError(name)


class Tracer:
    """Writes span records and, when OTLP is set, exports them. Safe to use from several threads."""

    def __init__(self, output: _Output, file: BinaryIO | None, service: str, host: str) -> None:
        self._output = output
        self._file = file
        self._service = service
        self._host = host

    def start(
        self,
        name: str,
        *,
        trace_id: str | None = None,
        span_id: str | None = None,
        parent: str | None = None,
        kind: str = KIND_INTERNAL,
    ) -> Span:
        """Begin a span named name, now. An id not given, or empty, is made; parent is the parent span id."""
        start = Record(
            name=name,
            kind=kind,
            trace_id=trace_id or new_trace_id(),
            span_id=span_id or new_span_id(),
            parent=parent or None,
            service=self._service,
            host=self._host,
            start_ns=self._output.now(),
            end_ns=0,
            status="",
            reason="",
        )
        return Span(self._output, start)

    def append(self, lines: Iterable[bytes | str]) -> None:
        """Write span lines made elsewhere, each exactly as given, and export those that read as records.

        A line that is not one line of JSON is dropped and logged. lines is a
        collection of lines; one str or bytes is refused with TypeError rather
        than read a character at a time.
        """
        if isinstance(lines, str | bytes):
            message = "append takes a collection of lines, not one line"
            raise TypeError(message)
        for given in lines:
            # surrogatepass keeps a lone surrogate as bytes that are not UTF-8, so the line is dropped, not raised.
            line = given.encode("utf-8", "surrogatepass") if isinstance(given, str) else bytes(given)
            if not _is_one_json_line(line):
                self._output.log.error("span line dropped: not one line of JSON")
                continue
            self._output.write(line)
            try:
                record = decode(line)
            except TraceError:
                continue
            self._output.export(record)

    def close(self, timeout: float | None = None) -> None:
        """Send what the exporter holds, then close the file open_tracer opened.

        timeout bounds the send in seconds, as the context does for Go's
        Close; what is unsent at the deadline is dropped and logged as
        `spans not exported`. None waits for the SDK's own export timeout.
        """
        self._output.close_exporter(timeout)
        if self._file is not None:
            self._file.close()


class TracerOptions(TypedDict, total=False):
    """The seams open_tracer takes by keyword, each optional."""

    writer: Writer | None
    now: Callable[[], int] | None
    logger: logging.Logger | None
    getenv: Callable[[str], str | None] | None


def open_tracer(spans_path: str | os.PathLike[str], service: str, host: str, **options: Unpack[TracerOptions]) -> Tracer:
    """Append span lines to spans_path, making its directory, for spans of service on host.

    writer takes the lines in place of spans_path, which is then not opened.
    now reads nanoseconds since the epoch, time.time_ns by default. logger
    takes the tracer's own error lines. getenv reads the OTLP settings,
    os.environ.get by default; with an endpoint set, the trace extra must be
    installed or ImportError is raised.
    """
    settings = _settings(options.get("getenv") or os.environ.get)
    exporter: Exporter | None = None
    refused = None
    if settings is not None:
        refused = _endpoint_refused(settings[0])
        if refused is None:
            exporter = _otlp().Exporter(*settings)
    file = None
    writer = options.get("writer")
    if writer is None:
        file = _open_append(spans_path)
        writer = file
    logger = options.get("logger") or logging.getLogger("petstore.trace")
    output = _Output(writer, options.get("now") or time.time_ns, logger, exporter, refused)
    return Tracer(output, file, service, host)

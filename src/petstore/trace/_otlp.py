"""OTLP export through the OpenTelemetry SDK, and reading an export back into records.

This module needs the trace extra, petstore[trace]; petstore.trace imports it
only when an endpoint is set or from_otlp is called.

What the record has and OpenTelemetry does not travels in attributes:
omniglove.reason carries the reason on every span; omniglove.status carries
"cancelled", which has no OpenTelemetry status code, the span's own status
then being unset; omniglove.json lists, sorted, the attrs whose value is
null, a list or an object, each sent as its canonical JSON text.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING

from google.protobuf.message import DecodeError
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.trace.v1.trace_pb2 import Span as ProtoSpan
from opentelemetry.proto.trace.v1.trace_pb2 import Status as ProtoStatus
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.id_generator import IdGenerator
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import NonRecordingSpan, SpanContext, SpanKind, Status, StatusCode, TraceFlags, set_span_in_context

from petstore.trace._record import _INT64, Event, Record, TraceError, _value

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.util.types import AttributeValue

ATTR_REASON = "omniglove.reason"
ATTR_STATUS = "omniglove.status"
ATTR_JSON = "omniglove.json"

_SERVICE = "service.name"
_HOST = "host.name"
_LAST_NS = 2**63 - 1

_TO_KIND = {
    "server": SpanKind.SERVER,
    "client": SpanKind.CLIENT,
    "producer": SpanKind.PRODUCER,
    "consumer": SpanKind.CONSUMER,
}
_FROM_KIND = {
    ProtoSpan.SPAN_KIND_SERVER: "server",
    ProtoSpan.SPAN_KIND_CLIENT: "client",
    ProtoSpan.SPAN_KIND_PRODUCER: "producer",
    ProtoSpan.SPAN_KIND_CONSUMER: "consumer",
}

# The ids the caller chose, handed to the SDK for the one start_span that reads them.
_chosen: ContextVar[tuple[int, int]] = ContextVar("petstore.trace.chosen")


class _ChosenIds(IdGenerator):
    """Hands the SDK the trace and span id the record already has."""

    def generate_span_id(self) -> int:
        """Return the chosen span id."""
        return _chosen.get()[1]

    def generate_trace_id(self) -> int:
        """Return the chosen trace id."""
        return _chosen.get()[0]


class _Watched(SpanExporter):
    """Passes each batch to the OTLP exporter and keeps the first failure, which the SDK only logs."""

    def __init__(self, inner: SpanExporter, endpoint: str) -> None:
        self._inner = inner
        self._endpoint = endpoint
        self._lock = threading.Lock()
        self._stopped = False
        self.failure: str | None = None

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Export a batch, noting a failure."""
        result = self._inner.export(spans)
        if result is not SpanExportResult.SUCCESS:
            with self._lock:
                self.failure = self.failure or f"{len(spans)} spans not accepted by {self._endpoint}"
        return result

    def shutdown(self) -> None:
        """Stop the OTLP exporter once, which also ends a retry it is waiting on."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Flush the OTLP exporter."""
        return self._inner.force_flush(timeout_millis)


def _hex_id(text: str | None, digits: int) -> int | None:
    """Read an id of so many lower-case hex digits, not all zeros; None otherwise."""
    if not text or not re.fullmatch(f"[0-9a-f]{{{digits}}}", text):
        return None
    return int(text, 16) or None


def _scalar(value: object) -> AttributeValue | None:
    """Return a value the SDK carries as itself, or None for one it does not."""
    match value:
        case bool() | str():
            return value
        case int() if -_INT64 <= value < _INT64:
            return value
        case int() | float():
            number = float(value)
            if math.isnan(number) or math.isinf(number):
                message = f"{number} has no JSON form"
                raise TraceError(message)
            return number
    return None


def to_attributes(attrs: Mapping[str, object]) -> dict[str, AttributeValue]:
    """Map attrs onto OpenTelemetry attributes, sending null, lists and objects as canonical JSON named in ATTR_JSON."""
    out: dict[str, AttributeValue] = {}
    as_json: list[str] = []
    for key, value in attrs.items():
        scalar = _scalar(value)
        if scalar is None:
            scalar = _value(value)
            as_json.append(key)
        out[key] = scalar
    if as_json:
        out[ATTR_JSON] = sorted(as_json)
    return out


def _start_context(trace_id: int, parent: str | None) -> Context:
    """Return a context whose current span is the remote parent, or an empty one for a root."""
    parent_id = _hex_id(parent, 16)
    if parent_id is None:
        return Context()
    remote = SpanContext(trace_id, parent_id, is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    return set_span_in_context(NonRecordingSpan(remote), Context())


class Exporter:
    """Sends records over OTLP, one SDK provider per service and host, since a provider names one resource."""

    def __init__(self, endpoint: str, headers: dict[str, str]) -> None:
        self._endpoint = endpoint
        self._headers = headers
        self._lock = threading.Lock()
        self._providers: dict[tuple[str, str], tuple[TracerProvider, _Watched]] = {}

    def _provider(self, service: str, host: str) -> TracerProvider:
        """Return the provider for a service and host, making it once."""
        with self._lock:
            made = self._providers.get((service, host))
            if made is None:
                watched = _Watched(OTLPSpanExporter(endpoint=self._endpoint, headers=self._headers), self._endpoint)
                provider = TracerProvider(
                    sampler=ALWAYS_ON,
                    resource=Resource({_SERVICE: service, _HOST: host}),
                    id_generator=_ChosenIds(),
                    shutdown_on_exit=False,
                )
                provider.add_span_processor(BatchSpanProcessor(watched))
                made = self._providers[service, host] = (provider, watched)
            return made[0]

    def add(self, record: Record) -> None:
        """Export one record. One whose ids are not hex, or whose attrs have no JSON form, is not exported."""
        trace_id, span_id = _hex_id(record.trace_id, 32), _hex_id(record.span_id, 16)
        try:
            attrs = to_attributes(record.attrs)
        except TraceError, OverflowError:
            return
        if trace_id is None or span_id is None:
            return
        attrs[ATTR_REASON] = record.reason
        if record.status == "cancelled":
            attrs[ATTR_STATUS] = record.status
        tracer = self._provider(record.service, record.host).get_tracer("petstore.trace")
        token = _chosen.set((trace_id, span_id))
        try:
            span = tracer.start_span(
                record.name,
                context=_start_context(trace_id, record.parent),
                kind=_TO_KIND.get(record.kind, SpanKind.INTERNAL),
                attributes=attrs,
                start_time=record.start_ns,
            )
        finally:
            _chosen.reset(token)
        for event in record.events:
            try:
                event_attrs = to_attributes(event.attrs)
            except TraceError, OverflowError:
                continue
            span.add_event(event.name, event_attrs, timestamp=event.time_ns)
        if record.status == "ok":
            span.set_status(Status(StatusCode.OK))
        elif record.status == "error":
            span.set_status(Status(StatusCode.ERROR, record.reason))
        span.end(end_time=record.end_ns)

    def close(self, timeout: float | None = None) -> str | None:
        """Flush and stop every provider, returning the export failures, if any.

        With a timeout in seconds, a flush still running at the deadline is
        stopped, abandoning what it had not sent, and reported as a failure.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            made = list(self._providers.values())
        failures = []
        for provider, watched in made:
            stopping = threading.Thread(target=provider.shutdown, daemon=True)
            stopping.start()
            stopping.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
            if stopping.is_alive():
                watched.shutdown()
                failures.append(f"export to {self._endpoint} not finished within {timeout}s")
            elif watched.failure:
                failures.append(watched.failure)
        return "; ".join(failures) or None


def _from_value(value: AnyValue) -> object:
    """Read one scalar OTLP value; anything else is None."""
    match value.WhichOneof("value"):
        case "bool_value":
            return value.bool_value
        case "int_value":
            return value.int_value
        case "double_value" if math.isfinite(value.double_value):
            return value.double_value
        case "string_value":
            return value.string_value
    return None


def _refuse(name: str) -> object:
    """Refuse NaN and Infinity, which JSON does not have."""
    message = f"{name} is not JSON"
    raise TraceError(message)


def _from_key_values(pairs: Sequence[KeyValue]) -> dict[str, object]:
    """Read OTLP attributes back into attrs, decoding those ATTR_JSON names."""
    out: dict[str, object] = {}
    as_json: list[str] = []
    for pair in pairs:
        if pair.key == ATTR_JSON:
            as_json.extend(v.string_value for v in pair.value.array_value.values)
        else:
            out[pair.key] = _from_value(pair.value)
    for key in as_json:
        text = out.get(key)
        try:
            out[key] = json.loads(text if isinstance(text, str) else "", parse_constant=_refuse)
        except ValueError as problem:
            message = f"{key}: {problem}"
            raise TraceError(message) from None
    return out


def _nanoseconds(ns: int) -> int:
    """Hold a time past int64's range, the year 2262, at its end."""
    return min(ns, _LAST_NS)


def _from_span(span: ProtoSpan, service: str, host: str) -> Record:
    """Read one exported span back into a record."""
    attrs = _from_key_values(span.attributes)
    status = "error" if span.status.code == ProtoStatus.STATUS_CODE_ERROR else "ok"
    told = attrs.pop(ATTR_STATUS, None)
    reason = attrs.pop(ATTR_REASON, None)
    events = tuple(Event(event.name, _nanoseconds(event.time_unix_nano), _from_key_values(event.attributes)) for event in span.events)
    return Record(
        name=span.name,
        kind=_FROM_KIND.get(span.kind, "internal"),
        trace_id=span.trace_id.hex(),
        span_id=span.span_id.hex(),
        parent=span.parent_span_id.hex() or None,
        service=service,
        host=host,
        start_ns=_nanoseconds(span.start_time_unix_nano),
        end_ns=_nanoseconds(span.end_time_unix_nano),
        status=told if isinstance(told, str) else status,
        reason=reason if isinstance(reason, str) else "",
        attrs=attrs,
        events=events,
    )


def from_otlp(body: bytes) -> list[Record]:
    """Read an OTLP/HTTP protobuf trace export, as the SDK's exporter sends it, back into records."""
    request = ExportTraceServiceRequest()
    try:
        request.ParseFromString(body)
    except DecodeError as problem:
        message = f"not an OTLP trace export: {problem}"
        raise TraceError(message) from None
    records: list[Record] = []
    for resource_spans in request.resource_spans:
        where = _from_key_values(resource_spans.resource.attributes)
        service, host = where.get(_SERVICE), where.get(_HOST)
        for scope_spans in resource_spans.scope_spans:
            records.extend(
                _from_span(span, service if isinstance(service, str) else "", host if isinstance(host, str) else "") for span in scope_spans.spans
            )
    return records

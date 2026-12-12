"""Spans written as omniglove's O3 line, byte for byte as spackler's trace writes them, and exported over OTLP.

    tracer = open_tracer("/var/log/app/spans.jsonl", "app", host)
    span = tracer.start("deliver", kind=KIND_PRODUCER)
    span.event("underrun", {"frames": 3})
    span.end(STATUS_OK, "delivered", {"bytes": 10})
    tracer.close()

Every span ends with a status and a reason: why it stopped. One ended
without a reason is written with UNSTATED and an error line on the logger.
The caller may choose a span's ids, since an id can travel in a message
before its span ends; otherwise they are made at start.

encode and decode give the one canonical line, so one reader serves Go and
Python programs alike.

OTLP export is off unless OTEL_EXPORTER_OTLP_TRACES_ENDPOINT or
OTEL_EXPORTER_OTLP_ENDPOINT is set; headers come from the matching _HEADERS
variable. Spans go through the SDK's batch processor, which never blocks
the caller, and close flushes it. Export needs the trace extra,
petstore[trace]; without it this module still imports and writes lines, and
only a set endpoint or from_otlp raises ImportError. from_otlp reads what was
exported back into records.

A Tracer and its spans are safe to use from several threads.
"""

from __future__ import annotations

from petstore.trace._record import Event, Record, TraceError, decode, encode, format_time, parse_time
from petstore.trace._tracer import (
    KIND_CLIENT,
    KIND_CONSUMER,
    KIND_INTERNAL,
    KIND_PRODUCER,
    KIND_SERVER,
    STATUS_CANCELLED,
    STATUS_ERROR,
    STATUS_OK,
    UNSTATED,
    Span,
    Tracer,
    TracerOptions,
    Writer,
    from_otlp,
    new_span_id,
    new_trace_id,
    open_tracer,
    parse_traceparent,
)

__all__ = [
    "KIND_CLIENT",
    "KIND_CONSUMER",
    "KIND_INTERNAL",
    "KIND_PRODUCER",
    "KIND_SERVER",
    "STATUS_CANCELLED",
    "STATUS_ERROR",
    "STATUS_OK",
    "UNSTATED",
    "Event",
    "Record",
    "Span",
    "TraceError",
    "Tracer",
    "TracerOptions",
    "Writer",
    "decode",
    "encode",
    "format_time",
    "from_otlp",
    "new_span_id",
    "new_trace_id",
    "open_tracer",
    "parse_time",
    "parse_traceparent",
]

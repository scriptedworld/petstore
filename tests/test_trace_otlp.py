"""Tests for OTLP export, against a real HTTP server on the loopback receiving the SDK's protobuf."""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from petstore.trace import KIND_CONSUMER, STATUS_ERROR, STATUS_OK, Record, TraceError, decode, encode, from_otlp
from tests.test_trace_tracer import Harness, harness

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

DATA = Path(__file__).parent / "data"
REFUSED = 400
# Seconds close is given, and the most it may take: the SDK alone retries a refused connection for ten.
CLOSE_WITHIN = 0.5
CLOSED_BY = 3.0


def _lines(name: str) -> list[str]:
    """Read a fixture file as its lines, split on newline alone: splitlines also splits on U+2028."""
    return (DATA / name).read_text(encoding="utf-8").removesuffix("\n").split("\n")


class Collector(ThreadingHTTPServer):
    """An OTLP endpoint on the loopback that keeps every request, answering with status."""

    def __init__(self, status: int) -> None:
        """Listen on a free loopback port."""
        super().__init__(("127.0.0.1", 0), _Keep)
        self.status = status
        self.lock = threading.Lock()
        self.bodies: list[bytes] = []
        self.paths: list[str] = []
        self.headers: list[dict[str, str]] = []

    @property
    def url(self) -> str:
        """The server's base URL."""
        return f"http://127.0.0.1:{self.server_address[1]}"

    def records(self) -> list[Record]:
        """Read back every request kept."""
        with self.lock:
            return [record for body in self.bodies for record in from_otlp(body)]


class _Keep(BaseHTTPRequestHandler):
    """Keeps a request on its Collector."""

    server: Collector

    def do_POST(self) -> None:
        """Keep the request and answer with the collector's status."""
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        with self.server.lock:
            self.server.bodies.append(body)
            self.server.paths.append(self.path)
            self.server.headers.append({k.lower(): v for k, v in self.headers.items()})
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture
def serve() -> Iterator[Callable[[int], Collector]]:
    """Start collectors answering with a given status, each on a thread, and stop them after the test."""
    started: list[Collector] = []

    def start(status: int = 200) -> Collector:
        collector = Collector(status)
        threading.Thread(target=collector.serve_forever, daemon=True).start()
        started.append(collector)
        return collector

    yield start
    for collector in started:
        collector.shutdown()
        collector.server_close()


def otlp(settings: dict[str, str]) -> Callable[[str], str | None]:
    """Serve OTLP settings from a dict."""
    return settings.get


def exported_to(collector: Collector) -> Harness:
    """Open a tracer exporting to collector's traces endpoint."""
    return harness(getenv=otlp({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"{collector.url}/v1/traces"}))


# COVERS FR-11.13 | positive
def test_otlp_round_trip_is_lossless(serve: Callable[[int], Collector]) -> None:
    """What is exported, read back with from_otlp, encodes to the expected line byte for byte.

    The fixture's spans cover cancelled, an error, events, a parent, nested and
    null values; the tracer's own span adds a list in an event and an empty object.
    """
    collector = serve(200)
    h = exported_to(collector)
    inputs, expected = _lines("conformance-in.jsonl"), _lines("conformance-out.jsonl")
    h.tracer.append(inputs)
    own = h.tracer.start("own", kind=KIND_CONSUMER, parent="cd" * 8)
    own.event("e", {"list": [1, "x"]})
    own.end(STATUS_ERROR, "failed", {"n": 1, "flag": True, "obj": {}, "none": None})
    h.tracer.close()

    want = {decode(line).span_id: line for line in [*expected, h.written()[len(inputs)]]}
    got = collector.records()
    assert sorted(r.span_id for r in got) == sorted(want)
    for record in got:
        assert encode(record) == want[record.span_id]
        assert decode(encode(record)) == record


# COVERS FR-11.12 | positive
def test_otlp_goes_to_the_base_endpoint_with_its_headers(serve: Callable[[int], Collector]) -> None:
    """A base endpoint gets /v1/traces, and its headers are read percent-decoded with + kept, skipping malformed pairs."""
    collector = serve(200)
    h = harness(
        getenv=otlp(
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"{collector.url}/",
                "OTEL_EXPORTER_OTLP_HEADERS": "api-key=s%20ecret, broken, =x, bad=%zz, plus=a+b",
            }
        )
    )
    h.tracer.start("x").end(STATUS_OK, "done")
    h.tracer.close()

    assert collector.paths == ["/v1/traces"]
    assert collector.headers[0]["api-key"] == "s ecret"
    assert collector.headers[0]["plus"] == "a+b"
    assert "bad" not in collector.headers[0]
    assert [r.name for r in collector.records()] == ["x"]
    assert h.kept.records == []


# COVERS FR-11.12 | negative
def test_otlp_is_off_without_an_endpoint(serve: Callable[[int], Collector]) -> None:
    """Headers alone send nothing."""
    collector = serve(200)
    h = harness(getenv=otlp({"OTEL_EXPORTER_OTLP_HEADERS": "a=b"}))
    h.tracer.start("x").end(STATUS_OK, "done")
    h.tracer.close()

    assert collector.bodies == []


# COVERS FR-11.12 | negative
@pytest.mark.parametrize("endpoint", ["collector:4318", "ftp://c/v1/traces", "http://", "http://[::1"])
def test_a_malformed_endpoint_is_logged_at_close(endpoint: str) -> None:
    """An endpoint that is not an http or https URL with a host sends nothing; the span is still written, and close logs why."""
    h = harness(getenv=otlp({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": endpoint}))
    h.tracer.start("x").end(STATUS_OK, "done")
    h.tracer.close()

    assert len(h.written()) == 1
    (message,) = h.kept.messages()
    assert message.startswith("spans not exported: "), message
    assert "http or https" in message


# COVERS FR-11.18 | positive
def test_close_gives_up_at_its_timeout() -> None:
    """An export still retrying an unreachable endpoint is abandoned at close's timeout and logged."""
    h = harness(getenv=otlp({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:1/v1/traces"}))
    h.tracer.start("x").end(STATUS_OK, "done")
    began = time.monotonic()
    h.tracer.close(timeout=CLOSE_WITHIN)

    assert time.monotonic() - began < CLOSED_BY
    (message,) = h.kept.messages()
    assert message.startswith("spans not exported: "), message
    assert f"not finished within {CLOSE_WITHIN}s" in message


# COVERS FR-11.12 | edge
def test_a_refused_export_is_logged_at_close(serve: Callable[[int], Collector]) -> None:
    """An endpoint refusing the export is logged at close, never raised to the caller of end."""
    collector = serve(REFUSED)
    h = exported_to(collector)
    h.tracer.start("x").end(STATUS_OK, "done")
    h.tracer.close()

    assert collector.bodies
    (message,) = h.kept.messages()
    assert message.startswith("spans not exported: "), message


# COVERS FR-11.12 | edge
def test_a_span_otlp_cannot_carry_is_written_and_not_exported(serve: Callable[[int], Collector]) -> None:
    """A line whose ids are not hex is still written, and only spans that can be exported are."""
    collector = serve(200)
    h = exported_to(collector)
    odd = '{"span_id":"not-hex","start":"2026-12-10T18:00:00Z","end":"2026-12-10T18:00:00Z"}'
    h.tracer.append([odd, '{"no":"span"}'])
    h.tracer.start("kept").end(STATUS_OK, "done")
    h.tracer.close()

    assert h.written()[:2] == [odd, '{"no":"span"}']
    assert [r.name for r in collector.records()] == ["kept"]


# COVERS FR-11.14 | negative
@pytest.mark.parametrize("body", [b"\xff\xff", b"\x0a\x05\x0a\x03\x0a"])
def test_from_otlp_refuses_what_is_not_an_export(body: bytes) -> None:
    """Bytes that are not an OTLP trace export are refused."""
    with pytest.raises(TraceError):
        from_otlp(body)


# COVERS FR-11.14 | positive
def test_from_otlp_reads_an_empty_export() -> None:
    """An export with no spans reads as no records."""
    assert from_otlp(b"") == []

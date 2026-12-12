"""Tests for petstore.metrics.export, against a real HTTP server on the loopback receiving the SDK's protobuf."""

from __future__ import annotations

import json
import logging
import math
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.metrics.v1.metrics_pb2 import AggregationTemporality, Metric, NumberDataPoint

import petstore
from petstore import metrics
from petstore.proc import capture
from tests.test_trace_otlp import Collector

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

DATA = Path(__file__).parent / "data"
UNREACHABLE = "http://127.0.0.1:1"
# Seconds close is given, and the most it may take: the SDK alone retries a refused connection for ten.
CLOSE_WITHIN = 0.5
CLOSED_BY = 3.0
WAIT = 5.0
BEFORE_RESET = 5

type Point = dict[str, object]


@pytest.fixture
def collector() -> Iterator[Collector]:
    """Start a collector answering 200 on a thread, and stop it after the test."""
    started = Collector(200)
    threading.Thread(target=started.serve_forever, daemon=True).start()
    yield started
    started.shutdown()
    started.server_close()


def otlp(settings: dict[str, str]) -> Callable[[str], str | None]:
    """Serve OTLP settings from a dict."""
    return settings.get


def _point(dp: NumberDataPoint, kind: str) -> Point:
    """Read one data point as the fixture writes it."""
    number = dp.WhichOneof("value")
    point: Point = {
        "kind": kind,
        "number": "int" if number == "as_int" else "double",
        "value": dp.as_int if number == "as_int" else dp.as_double,
    }
    for kv in dp.attributes:
        point[kv.key] = kv.value.double_value
    return point


def _kind(metric: Metric) -> tuple[str, list[NumberDataPoint]]:
    """Name a metric's kind as the fixture does, with its points."""
    if metric.WhichOneof("data") == "sum":
        s = metric.sum
        cumulative = s.aggregation_temporality == AggregationTemporality.AGGREGATION_TEMPORALITY_CUMULATIVE
        kind = "cumulative-monotonic-sum" if cumulative and s.is_monotonic else "other-sum"
        return kind, list(s.data_points)
    return "gauge", list(metric.gauge.data_points)


def decode(body: bytes) -> tuple[dict[str, str], dict[str, list[Point]]]:
    """Read one request as its resource attributes and every point by metric name."""
    request = ExportMetricsServiceRequest()
    request.ParseFromString(body)
    resource: dict[str, str] = {}
    points: dict[str, list[Point]] = {}
    for rm in request.resource_metrics:
        resource.update({kv.key: kv.value.string_value for kv in rm.resource.attributes})
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                kind, dps = _kind(metric)
                points.setdefault(metric.name, []).extend(_point(dp, kind) for dp in dps)
    return resource, points


def last(collector: Collector) -> tuple[dict[str, str], dict[str, list[Point]]]:
    """Read the last request kept."""
    with collector.lock:
        assert collector.bodies, "nothing exported"
        return decode(collector.bodies[-1])


def requests(collector: Collector) -> int:
    """Count the requests kept."""
    with collector.lock:
        return len(collector.bodies)


def arrive(collector: Collector, n: int) -> None:
    """Wait for n more requests."""
    want = requests(collector) + n
    deadline = time.monotonic() + WAIT
    while requests(collector) < want:
        assert time.monotonic() < deadline, "no export arrived"
        time.sleep(0.005)


def sent_with(collector: Collector, *names: str) -> dict[str, list[Point]]:
    """Wait for a request carrying every one of names, returning its points."""
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        arrive(collector, 1)
        _, points = last(collector)
        if all(points.get(name) for name in names):
            return points
    pytest.fail(f"{names} never sent")


def record(recorder: metrics.StatsRecorder, steps: list[dict[str, Any]]) -> None:
    """Record the fixture's steps into recorder."""
    for step in steps:
        if "counter" in step:
            recorder.counter(step["counter"])(step["add"])
        else:
            measure = recorder.measure(step["measure"], under=step["under"])
            for x in step["observe"]:
                measure(x)


# COVERS FR-7.14, FR-7.15, FR-7.16 | positive
def test_export_sends_what_the_shared_fixture_says(collector: Collector) -> None:
    """Counters and measures made before export and after it reach the wire as metrics-export.json says, under the resource given."""
    fixture = json.loads((DATA / "metrics-export.json").read_text(encoding="utf-8"))
    recorder = metrics.StatsRecorder()
    record(recorder, fixture["before"])
    exporter = metrics.export(
        recorder, "svc", "box", getenv=otlp({"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": f"{collector.url}/v1/metrics"}), interval=0.01
    )
    try:
        arrive(collector, 1)
        record(recorder, fixture["after"])
        sent_with(collector, "late", "wait.under")
    finally:
        exporter.close()

    resource, points = last(collector)
    assert resource == {"service.name": "svc", "host.name": "box"}
    assert points == fixture["sent"]


# COVERS FR-7.14 | positive
def test_export_goes_to_the_base_endpoint_with_its_headers(collector: Collector) -> None:
    """A base endpoint gets /v1/metrics, with the base headers percent-decoded and a + kept."""
    recorder = metrics.StatsRecorder()
    recorder.counter("hits")()
    settings = {
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"{collector.url}/",
        "OTEL_EXPORTER_OTLP_HEADERS": "api-key=s%20ecret, broken, =x, plus=a+b",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS": "api-key=wrong",
    }
    metrics.export(recorder, "s", "h", getenv=otlp(settings)).close()

    assert collector.paths == ["/v1/metrics"]
    assert collector.headers[0]["api-key"] == "s ecret"
    assert collector.headers[0]["plus"] == "a+b"


# COVERS FR-7.14 | edge
def test_the_metrics_endpoint_takes_its_own_headers(collector: Collector) -> None:
    """The metrics endpoint is used as given, with the metrics headers rather than the base ones."""
    recorder = metrics.StatsRecorder()
    recorder.counter("hits")()
    settings = {
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": f"{collector.url}/custom",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS": "api-key=right",
        "OTEL_EXPORTER_OTLP_HEADERS": "api-key=wrong",
    }
    metrics.export(recorder, "s", "h", getenv=otlp(settings)).close()

    assert collector.paths == ["/custom"]
    assert collector.headers[0]["api-key"] == "right"


# COVERS FR-7.14 | negative
def test_export_is_off_without_an_endpoint(collector: Collector) -> None:
    """With no endpoint set nothing is sent, and closing does nothing, twice."""
    recorder = metrics.StatsRecorder()
    recorder.counter("hits")()
    exporter = metrics.export(recorder, "s", "h", getenv=otlp({"OTEL_EXPORTER_OTLP_HEADERS": "a=b"}), interval=0.001)
    time.sleep(0.02)
    exporter.close()
    exporter.close()

    assert requests(collector) == 0


# COVERS FR-7.16 | negative
def test_other_metrics_are_skipped(collector: Collector) -> None:
    """A metric of another kind is skipped, whenever it is added."""

    class Latest(metrics.Metric[int]):
        """Reports an int, which only a Counter's kind may send."""

        def snapshot(self) -> int:
            return 1

        def reset(self) -> None:
            """Nothing to forget."""

    recorder = metrics.StatsRecorder()
    recorder.add("other", Latest())
    hits = recorder.counter("hits")
    exporter = metrics.export(recorder, "s", "h", getenv=otlp({"OTEL_EXPORTER_OTLP_ENDPOINT": collector.url}))
    recorder.add("later", Latest())
    hits()
    exporter.close()

    assert last(collector)[1] == {"hits": [{"kind": "cumulative-monotonic-sum", "number": "int", "value": 1}]}


# COVERS FR-7.18 | positive
def test_export_sends_every_interval_and_a_reset_counter_falls(collector: Collector) -> None:
    """Sends arrive every interval while open, and after reset the counter's sum falls at the next send."""
    recorder = metrics.StatsRecorder()
    hits = recorder.counter("hits")
    hits(BEFORE_RESET)
    exporter = metrics.export(recorder, "s", "h", getenv=otlp({"OTEL_EXPORTER_OTLP_ENDPOINT": collector.url}), interval=0.01)
    try:
        arrive(collector, 2)
        assert last(collector)[1]["hits"][0]["value"] == BEFORE_RESET
        recorder.reset()
        hits()
    finally:
        exporter.close()

    assert last(collector)[1]["hits"][0]["value"] == 1


# COVERS FR-7.18 | negative
def test_close_reports_an_unreachable_endpoint() -> None:
    """A send nobody answers is raised by close within its timeout, never by recording; closing again raises the same."""
    recorder = metrics.StatsRecorder()
    exporter = metrics.export(recorder, "s", "h", getenv=otlp({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}))
    recorder.counter("hits")()
    started = time.monotonic()
    with pytest.raises(metrics.StatsError) as first:
        exporter.close(CLOSE_WITHIN)
    assert time.monotonic() - started < CLOSED_BY
    with pytest.raises(metrics.StatsError) as again:
        exporter.close(CLOSE_WITHIN)
    assert str(again.value) == str(first.value)


# COVERS FR-7.17 | negative
@pytest.mark.parametrize(
    ("settings", "names", "interval"),
    [
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}, [], 0),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}, [], -1.0),
        ({}, [], 0),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}, [], math.nan),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}, [], math.inf),
        ({"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "localhost:4318"}, [], None),
        ({"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "ftp://h/x"}, [], None),
        ({"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http:///x"}, [], None),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}, ["1 bad name"], None),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}, ["bad name"], None),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}, [""], None),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}, ["a" * 256], None),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": UNREACHABLE}, ["load.count", "load"], None),
    ],
)
def test_export_refuses(settings: dict[str, str], names: list[str], interval: float | None) -> None:
    """An interval not positive and finite, endpoint off or on; an endpoint that is not an http or https URL with a host; a bad name; a clash."""
    recorder = metrics.StatsRecorder()
    for name in names:
        if name == "load":
            recorder.measure(name)
        else:
            recorder.counter(name)
    with pytest.raises(metrics.StatsError):
        metrics.export(recorder, "s", "h", getenv=otlp(settings), interval=interval)


# COVERS FR-7.17 | edge
def test_the_longest_valid_name_is_sent(collector: Collector) -> None:
    """A name of 255 characters, using every character a name may hold, is sent."""
    name = "Az09_.-/" + "a" * 247
    recorder = metrics.StatsRecorder()
    recorder.counter(name)()
    metrics.export(recorder, "s", "h", getenv=otlp({"OTEL_EXPORTER_OTLP_ENDPOINT": collector.url})).close()

    assert list(last(collector)[1]) == [name]


# COVERS FR-7.17 | negative
def test_a_later_bad_or_taken_name_is_skipped_and_logged_once(collector: Collector, caplog: pytest.LogCaptureFixture) -> None:
    """A bad name or a taken one made after export is skipped and logged once; every other metric goes on being sent."""
    recorder = metrics.StatsRecorder()
    recorder.counter("load.count")
    exporter = metrics.export(recorder, "s", "h", getenv=otlp({"OTEL_EXPORTER_OTLP_ENDPOINT": collector.url}), interval=0.01)
    with caplog.at_level(logging.ERROR, logger="petstore.metrics"):
        try:
            recorder.counter("1 bad name")()
            recorder.measure("load")
            recorder.counter("good")()
            sent_with(collector, "good")
            arrive(collector, 2)
        finally:
            exporter.close()

    _, points = last(collector)
    assert sorted(points) == ["good", "load.count"]
    assert points["load.count"][0]["kind"] == "cumulative-monotonic-sum"
    logged = sorted(r.getMessage() for r in caplog.records if r.name == "petstore.metrics")
    assert len(logged) == len(("1 bad name", "load")), logged
    assert "'1 bad name'" in logged[0]
    assert "'load.count' and 'load'" in logged[1]


# COVERS FR-7.19 | positive
def test_metrics_imports_and_records_without_the_extra(tmp_path: Path) -> None:
    """With no OpenTelemetry installed, the module imports and records, and exports nothing when off.

    With an endpoint set, export raises ImportError naming the extra.
    """
    bare = tmp_path / "bare"
    (bare / "petstore-0.0.0.dist-info").mkdir(parents=True)
    metadata = "Metadata-Version: 2.1\nName: petstore\nVersion: 0.0.0\n"
    (bare / "petstore-0.0.0.dist-info" / "METADATA").write_text(metadata, encoding="utf-8")
    child = (
        "import sys\n"
        f"sys.path[:0] = [{str(Path(petstore.__file__).parent.parent)!r}, {str(bare)!r}]\n"
        "import petstore.metrics as m\n"
        "r = m.StatsRecorder()\n"
        "r.counter('hits')(2)\n"
        "m.export(r, 's', 'h', getenv=lambda k: None).close()\n"
        "print(r.snapshot().count('hits'))\n"
        "try:\n"
        "    m.export(r, 's', 'h', getenv=lambda k: 'http://127.0.0.1:1')\n"
        "except ImportError as e:\n"
        "    print(e)\n"
    )

    finished = capture([sys.executable, "-S", "-c", child], check=True)

    assert finished.stdout.splitlines() == ["2", "OTLP export needs the OpenTelemetry SDK: install petstore[trace]"]

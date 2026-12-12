"""petstore.metrics over OTLP, through the OpenTelemetry SDK's periodic reader and a metric producer.

This module needs the trace extra, petstore[trace]; petstore.metrics imports
it only when export finds an endpoint.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import TYPE_CHECKING, Any, override

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    Gauge,
    Metric,
    MetricExporter,
    MetricExportResult,
    MetricProducer,
    MetricsData,
    NumberDataPoint,
    PeriodicExportingMetricReader,
    ScopeMetrics,
    Sum,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.util.instrumentation import InstrumentationScope

from petstore.metrics import Counter, Measure, StatsError, StatsRecorder

if TYPE_CHECKING:
    from collections.abc import Iterable

    from petstore.metrics import Metric as StatsMetric

_SCOPE = "petstore.metrics"
# What the OpenTelemetry SDK takes as an instrument name.
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_./-]{0,254}")
_STATS = ("min", "max", "mean", "stdev")

_logger = logging.getLogger("petstore.metrics")


def _exported_names(name: str, metric: StatsMetric[Any]) -> tuple[str, ...] | None:
    """Return the names metric is sent under, None for a kind not sent."""
    if isinstance(metric, Counter):
        return (name,)
    if isinstance(metric, Measure):
        names = tuple(f"{name}.{stat}" for stat in ("count", "total", *_STATS))
        return (*names, f"{name}.under") if metric.under else names
    return None


def _point(value: float, start_ns: int, now_ns: int, le: float | None = None) -> NumberDataPoint:
    """Return one data point, carrying attribute le when given."""
    return NumberDataPoint(attributes=None if le is None else {"le": le}, start_time_unix_nano=start_ns, time_unix_nano=now_ns, value=value)


def _gauge(name: str, points: list[NumberDataPoint]) -> Metric:
    """Return a gauge of points."""
    return Metric(name=name, description="", unit="", data=Gauge(data_points=points))


def _counter_data(name: str, counter: Counter, start_ns: int, now_ns: int) -> list[Metric]:
    """Return counter as a cumulative monotonic sum."""
    points = [_point(counter.snapshot(), start_ns, now_ns)]
    data = Sum(data_points=points, aggregation_temporality=AggregationTemporality.CUMULATIVE, is_monotonic=True)
    return [Metric(name=name, description="", unit="", data=data)]


def _measure_data(name: str, measure: Measure, start_ns: int, now_ns: int) -> list[Metric]:
    """Return measure as gauges: count and total always, the rest once it has an observation."""
    d = measure.snapshot()
    out = [_gauge(f"{name}.count", [_point(d.count, start_ns, now_ns)]), _gauge(f"{name}.total", [_point(float(d.total), start_ns, now_ns)])]
    if d.count == 0:
        return out
    for stat, value in zip(_STATS, (d.min, d.max, d.mean, d.stdev), strict=True):
        out.append(_gauge(f"{name}.{stat}", [_point(float(value or 0.0), start_ns, now_ns)]))
    if d.thresholds:
        under = [_point(at_or_below / d.count, start_ns, now_ns, le=float(x)) for x, (_, at_or_below) in d.thresholds.items()]
        out.append(_gauge(f"{name}.under", under))
    return out


class _Producer(MetricProducer):
    """Reads the recorder's counters and measures each time the SDK collects.

    A metric's names are claimed the first time it is seen and kept, so one
    added later never takes a name from one already sent.
    """

    def __init__(self, recorder: StatsRecorder) -> None:
        self._recorder = recorder
        self._lock = threading.Lock()
        self._since: dict[str, int] = {}
        self._taken: dict[str, str] = {}
        self._skipped: set[str] = set()

    def claim_held(self) -> None:
        """Claim every counter and measure the recorder holds now, raising StatsError at the first bad or shared name."""
        with self._lock:
            held = self._recorder.metrics
            now_ns = time.time_ns()
            for name in sorted(held):
                refused = self._claim(name, held[name], now_ns)
                if refused is not None:
                    raise StatsError(refused)

    def _claim(self, name: str, metric: StatsMetric[Any], now_ns: int) -> str | None:
        """Take the names metric sends under, or none of them, saying why."""
        names = _exported_names(name, metric)
        if names is None:
            return None
        for sent in names:
            if not _NAME.fullmatch(sent):
                return f"{sent!r} is not a valid instrument name: it must be a letter, then up to 254 of [A-Za-z0-9_.-/]"
            other = self._taken.get(sent)
            if other is not None:
                return f"{other!r} and {name!r} would both be exported as {sent!r}"
        for sent in names:
            self._taken[sent] = name
        self._since[name] = now_ns
        return None

    @override
    def produce(self, timeout_millis: float = 10_000) -> Iterable[ScopeMetrics]:
        """Return every counter and measure the recorder holds, skipping and logging once any whose name is bad or taken."""
        with self._lock:
            held = self._recorder.metrics
            now_ns = time.time_ns()
            out: list[Metric] = []
            for name in sorted(held):
                if name in self._skipped:
                    continue
                metric = held[name]
                if name not in self._since:
                    refused = self._claim(name, metric, now_ns)
                    if refused is not None:
                        self._skipped.add(name)
                        _logger.error("metric not exported: %s", refused)
                        continue
                if isinstance(metric, Counter):
                    out.extend(_counter_data(name, metric, self._since[name], now_ns))
                elif isinstance(metric, Measure):
                    out.extend(_measure_data(name, metric, self._since[name], now_ns))
        if not out:
            return []
        return [ScopeMetrics(scope=InstrumentationScope(_SCOPE), metrics=out, schema_url="")]


class _Watched(MetricExporter):
    """Passes each export to the OTLP exporter and keeps the first failure once closing, which the SDK only logs."""

    def __init__(self, inner: OTLPMetricExporter, endpoint: str) -> None:
        super().__init__()
        self._inner = inner
        self._endpoint = endpoint
        self._lock = threading.Lock()
        self._stopped = False
        self.closing = False
        self.failure: str | None = None

    def export(self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs: object) -> MetricExportResult:
        """Export, noting a failure while closing."""
        result = self._inner.export(metrics_data, timeout_millis=timeout_millis, **kwargs)
        if result is not MetricExportResult.SUCCESS:
            with self._lock:
                if self.closing:
                    self.failure = self.failure or f"metrics not accepted by {self._endpoint}"
        return result

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        """Flush the OTLP exporter."""
        return self._inner.force_flush(timeout_millis)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs: object) -> None:
        """Stop the OTLP exporter once, which also ends a retry it is waiting on."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        self._inner.shutdown(timeout_millis=timeout_millis, **kwargs)


class _Sender:
    """A running export: the provider and the exporter it sends through."""

    def __init__(self, provider: MeterProvider, watched: _Watched, endpoint: str) -> None:
        self._provider = provider
        self._watched = watched
        self._endpoint = endpoint

    def close(self, timeout: float | None) -> str | None:
        """Send what is recorded now and stop, returning why the send failed, if it did."""
        self._watched.closing = True
        stopping = threading.Thread(target=self._provider.shutdown, daemon=True)
        stopping.start()
        stopping.join(timeout)
        if stopping.is_alive():
            self._watched.shutdown()
            return f"export to {self._endpoint} not finished within {timeout}s"
        return self._watched.failure


def start(recorder: StatsRecorder, service: str, host: str, settings: tuple[str, dict[str, str]], interval: float | None) -> _Sender:
    """Claim the recorder's names, then start sending it every interval seconds to settings' endpoint with its headers.

    A bad or shared name raises StatsError.
    """
    endpoint, headers = settings
    producer = _Producer(recorder)
    producer.claim_held()
    watched = _Watched(OTLPMetricExporter(endpoint=endpoint, headers=headers), endpoint)
    reader = PeriodicExportingMetricReader(
        watched,
        export_interval_millis=None if interval is None else interval * 1000,
        metric_producers=[producer],
    )
    provider = MeterProvider(
        metric_readers=[reader],
        resource=Resource({"service.name": service, "host.name": host}),
        shutdown_on_exit=False,
    )
    return _Sender(provider, watched, endpoint)

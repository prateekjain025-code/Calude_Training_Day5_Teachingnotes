"""OpenTelemetry pipeline.

* Metrics: real OTel SDK ObservableGauges read through an InMemoryMetricReader each tick.
* Traces:  real OTel SDK TracerProvider; a custom SpanProcessor copies finished spans into the store.
* Logs:    stored in OTel LogRecord shape (severity, body, trace_id, service.name).
If OTEL_EXPORTER_OTLP_ENDPOINT is set, spans and metrics are additionally exported over OTLP/gRPC,
so a real Collector can sit alongside the in-process store.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable

from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.trace import StatusCode, set_span_in_context

METRIC_NAMES = ["latency_p99", "error_rate", "cpu_pct", "memory_pct", "disk_pct", "rps"]


class TelemetryStore:
    def __init__(self, maxlen: int = 1800):
        self.lock = threading.Lock()
        self.metrics: dict[tuple[str, str], deque] = {}
        self.logs: deque = deque(maxlen=3000)
        self.spans: deque = deque(maxlen=4000)
        self.maxlen = maxlen

    def add_metric(self, service: str, name: str, value: float, ts: float) -> None:
        with self.lock:
            self.metrics.setdefault((service, name), deque(maxlen=self.maxlen)).append((ts, float(value)))

    def add_log(self, service: str, severity: str, body: str, trace_id: str | None, ts: float) -> dict:
        rec = {"ts": ts, "service": service, "severity": severity, "body": body, "trace_id": trace_id}
        with self.lock:
            rec["id"] = f"log-{len(self.logs) + 1}-{int(ts * 1000) % 100000}"
            self.logs.append(rec)
        return rec

    def add_span(self, span: dict) -> None:
        with self.lock:
            self.spans.append(span)

    def series(self, service: str, metric: str, n: int = 120) -> list[tuple[float, float]]:
        with self.lock:
            return list(self.metrics.get((service, metric), []))[-n:]

    def latest(self, service: str, metric: str) -> float | None:
        s = self.series(service, metric, 1)
        return s[-1][1] if s else None

    def recent_logs(self, service: str | None = None, n: int = 40, severity: set[str] | None = None) -> list[dict]:
        with self.lock:
            rows = [l for l in self.logs if (service is None or l["service"] == service)
                    and (severity is None or l["severity"] in severity)]
        return rows[-n:]

    def slow_spans(self, service: str | None = None, n: int = 5, since: float = 0.0) -> list[dict]:
        with self.lock:
            rows = [s for s in self.spans if s["start"] >= since and not s["service"].startswith("agent.")
                    and (service is None or s["service"] == service)]
        return sorted(rows, key=lambda s: -s["duration_ms"])[:n]

    def agent_spans(self) -> list[dict]:
        with self.lock:
            return [s for s in self.spans if s["service"].startswith("agent.")]

    def clear(self) -> None:
        with self.lock:
            self.metrics.clear(); self.logs.clear(); self.spans.clear()


class StoreSpanProcessor(SpanProcessor):
    def __init__(self, store: TelemetryStore):
        self.store = store

    def on_end(self, span) -> None:  # ReadableSpan
        ctx = span.get_span_context()
        attrs = dict(span.attributes or {})
        parent = span.parent
        self.store.add_span({
            "trace_id": format(ctx.trace_id, "032x"),
            "span_id": format(ctx.span_id, "016x"),
            "parent_id": format(parent.span_id, "016x") if parent else None,
            "name": span.name,
            "service": str(attrs.get("service.name", "unknown")),
            "start": span.start_time / 1e9,
            "duration_ms": (span.end_time - span.start_time) / 1e6,
            "status": "ERROR" if span.status.status_code == StatusCode.ERROR else "OK",
            "attributes": {k: v for k, v in attrs.items() if k != "service.name"},
        })


class Telemetry:
    def __init__(self, store: TelemetryStore, state_fn: Callable[[], dict], otlp_endpoint: str = ""):
        self.store = store
        self.state_fn = state_fn
        resource = Resource.create({"service.name": "aiops-demo"})
        self.tp = TracerProvider(resource=resource)
        self.tp.add_span_processor(StoreSpanProcessor(store))
        self.reader = InMemoryMetricReader()
        readers = [self.reader]
        self.exporting = False
        if otlp_endpoint:
            try:
                from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
                from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
                from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
                from opentelemetry.sdk.trace.export import BatchSpanProcessor
                readers.append(PeriodicExportingMetricReader(
                    OTLPMetricExporter(endpoint=otlp_endpoint, insecure=True), export_interval_millis=5000))
                self.tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint, insecure=True)))
                self.exporting = True
            except Exception as e:  # exporter is optional
                print(f"[otel] OTLP export disabled: {e}")
        self.mp = MeterProvider(resource=resource, metric_readers=readers)
        meter = self.mp.get_meter("aiops.synthetic")
        for m in METRIC_NAMES:
            meter.create_observable_gauge(f"svc.{m}", callbacks=[self._callback(m)])
        self.tracer = self.tp.get_tracer("aiops")

    def _callback(self, metric: str):
        def cb(_options):
            for svc, vals in self.state_fn().items():
                yield Observation(vals[metric], {"service.name": svc})
        return cb

    def collect(self, ts: float | None = None) -> None:
        """Pull current metrics through the OTel SDK reader into the store."""
        ts = ts or time.time()
        data = self.reader.get_metrics_data()
        if not data:
            return
        for rm in data.resource_metrics:
            for sm in rm.scope_metrics:
                for m in sm.metrics:
                    name = m.name.removeprefix("svc.")
                    for dp in m.data.data_points:
                        self.store.add_metric(str(dp.attributes["service.name"]), name, dp.value, ts)

    def span(self, name: str, service: str, start: float, end: float, parent=None, error: bool = False, **attrs):
        sp = self.tracer.start_span(
            name, context=set_span_in_context(parent) if parent is not None else None,
            start_time=int(start * 1e9), attributes={"service.name": service, **attrs})
        if error:
            sp.set_status(StatusCode.ERROR)
        sp.end(end_time=int(end * 1e9))
        return sp

    def start_span(self, name: str, service: str, **attrs):
        return self.tracer.start_span(name, attributes={"service.name": service, **attrs})

    def shutdown(self) -> None:
        try:
            self.tp.shutdown(); self.mp.shutdown()
        except Exception:
            pass

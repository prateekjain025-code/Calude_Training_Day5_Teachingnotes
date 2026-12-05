"""Observability agent: watches OTel-derived signals, detects sustained threshold breaches, escalates to SRE."""
from __future__ import annotations

import statistics
import time
from collections import defaultdict

from ..config import load_prompt
from ..synthetic.world import downstream
from .handoff import Evidence, Handoff, SummaryOut, Trigger

DEPTH_ORDER = ["db", "inventory", "payments", "orders", "gateway"]  # callees first
CASCADING = {"latency_p99", "error_rate"}
OPEN = {"detected", "sre_investigating", "rca_investigating", "awaiting_human"}


class ObservabilityAgent:
    name = "observability"

    def __init__(self, engine):
        self.e = engine
        self.counters: dict[tuple[str, str], int] = defaultdict(int)
        self.cooldown_until: dict[str, int] = {}
        self.check_ms: list[float] = []

    def reset(self) -> None:
        self.counters.clear(); self.cooldown_until.clear(); self.check_ms.clear()

    def check(self) -> list[dict]:
        """Evaluate thresholds for the latest tick. Returns new breaches worth an incident."""
        t0 = time.perf_counter()
        e = self.e
        thr = e.thresholds
        sustain = thr["sustain_ticks"]
        hits: dict[str, dict] = {}
        for svc in e.world.state:
            for metric, cfg in thr["metrics"].items():
                v = e.store.latest(svc, metric)
                key = (svc, metric)
                if v is not None and v >= cfg["crit"]:
                    self.counters[key] += 1
                else:
                    self.counters[key] = 0
                # several metrics may breach together: report the one that breached first (highest counter),
                # ties broken by config order. Side effects (e.g. error_rate) then don't mask the cause.
                if self.counters[key] >= sustain and self.counters[key] > hits.get(svc, {}).get("sustained", 0):
                    hits[svc] = {"service": svc, "metric": metric, "value": v, "threshold": cfg["crit"],
                                 "sustained": self.counters[key]}
        open_svcs = {i["service"] for i in e.incidents.values() if i["status"] in OPEN}
        out = []
        for svc in DEPTH_ORDER:
            b = hits.get(svc)
            if not b or svc in open_svcs:
                continue
            # latency/error breaches propagate to callers, so a downstream incident explains them;
            # resource saturation (memory/cpu/disk) does not propagate and is always reported.
            if b["metric"] in CASCADING and (open_svcs & downstream(svc)):
                continue
            if e.world.tick < self.cooldown_until.get(svc, 0):
                continue
            out.append(b)
            open_svcs.add(svc)
        self.check_ms.append((time.perf_counter() - t0) * 1000)
        del self.check_ms[:-500]
        return out

    def build_handoff(self, inc: dict, breach: dict) -> Handoff:
        e = self.e
        svc, metric = breach["service"], breach["metric"]
        series = e.store.series(svc, metric, 40)
        vals = [v for _, v in series]
        recent, base = vals[-5:], vals[:-5] or vals
        mu = statistics.fmean(base)
        sd = statistics.pstdev(base) or 1e-9
        z = (vals[-1] - mu) / sd
        unit = e.thresholds["metrics"][metric].get("unit", "")
        evidence = [Evidence(kind="metric", ref=f"metric:{svc}.{metric}",
                             detail=f"last 5 values {[round(v, 1) for v in recent]}{unit}; baseline {mu:.1f}; z={z:.1f}")]
        for l in e.store.recent_logs(svc, 6, {"WARN", "ERROR"})[-3:]:
            evidence.append(Evidence(kind="log", ref=f"log:{l['id']}", detail=f"{l['severity']} {l['body']}"))
        for sp in e.store.slow_spans(svc, 2, since=time.time() - 60):
            evidence.append(Evidence(kind="trace", ref=f"trace:{sp['trace_id']}",
                                     detail=f"{sp['name']} {sp['duration_ms']:.0f}ms status={sp['status']}"))
        sev = "critical" if breach["value"] >= breach["threshold"] * 1.5 or metric == "error_rate" else "warning"

        def fallback() -> SummaryOut:
            return SummaryOut(summary=(f"{svc} {metric} is {breach['value']:.1f}{unit}, above the {breach['threshold']}"
                                       f"{unit} threshold for {breach['sustained']} consecutive ticks "
                                       f"(z={z:.1f} vs baseline)."))

        user = f"Service: {svc}\nMetric: {metric}\nObserved: {breach['value']:.1f}{unit}\n" \
               f"Threshold: {breach['threshold']}{unit}\nEvidence: " + "; ".join(x.detail for x in evidence)
        out, meta = e.llm.json(load_prompt("observability"), user, SummaryOut, agent=self.name, fallback=fallback)
        e.account(inc, self.name, meta)
        return Handoff(
            incident_id=inc["id"], from_agent="observability", to_agent="sre", severity=sev,
            trigger=Trigger(metric=metric, service=svc, value=round(breach["value"], 2),
                            threshold=breach["threshold"], sustained_ticks=breach["sustained"]),
            summary=out.summary, evidence=evidence,
            actions_taken=[f"Detected sustained breach and opened {inc['id']}"],
            confidence=min(0.99, 0.6 + min(abs(z), 8) * 0.04), status="escalated")

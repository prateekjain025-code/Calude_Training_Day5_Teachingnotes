"""RCA agent: reconstructs the incident, ranks root-cause hypotheses, hands off to the human."""
from __future__ import annotations

import json
import re
import statistics
import time

from ..config import load_prompt
from ..synthetic.world import SERVICES, downstream
from .handoff import Evidence, Handoff, Hypothesis, JudgeOut, RCAOut, Trigger

ACTION_FOR = {"bad_deploy": "rollback", "memory_leak": "restart", "disk_full": "clear_disk",
              "db_pool_exhaustion": "increase_pool"}
FIX_TEXT = {
    "bad_deploy": "Roll back the most recent release on the affected service and confirm error rate and latency recover.",
    "memory_leak": "Restart the affected pods to reclaim memory, then capture a heap dump to find the leak.",
    "disk_full": "Rotate and purge old logs to free disk, then fix log retention.",
    "db_pool_exhaustion": "Increase the DB connection pool size and recycle idle connections.",
    "dependency_failure": "Investigate the slow downstream dependency; consider a circuit breaker or failover.",
    "traffic_spike": "Scale out the affected service and review rate limiting.",
    "unknown": "Insufficient evidence; gather more telemetry before acting.",
}
PREVENT = {
    "bad_deploy": ["Add canary stage with automatic rollback on error-rate regression", "Contract-test payload schemas in CI"],
    "memory_leak": ["Add memory-growth alert at 70%", "Bound in-memory caches"],
    "disk_full": ["Enforce log rotation and retention", "Alert on disk > 75%"],
    "db_pool_exhaustion": ["Alert on pool wait time", "Load-test pool sizing"],
    "dependency_failure": ["Add timeouts and circuit breakers to downstream calls"],
    "traffic_spike": ["Enable autoscaling on request rate"],
    "unknown": ["Improve instrumentation around this service"],
}


def _norm(body: str) -> str:
    return re.sub(r"\d+(\.\d+)?", "N", body)


class RCAAgent:
    name = "rca"

    def __init__(self, engine):
        self.e = engine

    # ---------------- reconstruction
    def build_bundle(self, inc: dict, sre_h: dict) -> dict:
        e = self.e
        now = time.time()
        svc = inc["service"]
        thr = e.thresholds["metrics"]
        items: dict[str, dict] = {}  # ref -> {kind, detail, ts}

        for d in e.world.recent_deploys(now, 900):
            items[d["ref"]] = {"kind": "deploy", "ts": d["ts"], "detail": f"deploy {d['service']} {d['version']}"}

        for s in SERVICES:
            for m, cfg in thr.items():
                series = e.store.series(s, m, 120)
                if len(series) < 5:
                    continue
                vals = [v for _, v in series]
                cur = vals[-1]
                if cur < cfg["warn"]:
                    continue
                idx = len(vals) - 1
                while idx > 0 and vals[idx - 1] >= cfg["warn"]:
                    idx -= 1
                items[f"metric:{s}.{m}"] = {
                    "kind": "metric", "ts": series[idx][0],
                    "detail": f"{s}.{m} crossed warn {cfg['warn']} at onset, now {cur:.1f}; "
                              f"slope {(cur - vals[max(0, idx - 1)]) / max(1, len(vals) - idx):+.1f}/tick"}

        groups: dict[str, list[dict]] = {}
        for l in e.store.recent_logs(None, 400, {"WARN", "ERROR"}):
            if now - l["ts"] < 600:
                groups.setdefault(f"{l['service']}|{_norm(l['body'])}", []).append(l)
        for g in groups.values():
            first = g[0]
            items[f"log:{first['id']}"] = {"kind": "log", "ts": first["ts"],
                                           "detail": f"{first['service']} {first['severity']} x{len(g)}: {first['body']}"}

        for sp in e.store.slow_spans(None, 4, since=now - 120):
            items[f"trace:{sp['trace_id']}"] = {"kind": "trace", "ts": sp["start"],
                                                "detail": f"{sp['service']} {sp['name']} {sp['duration_ms']:.0f}ms {sp['status']}"}

        for i, a in enumerate(sre_h.get("actions_taken", [])):
            items[f"action:{i}"] = {"kind": "action", "ts": now, "detail": a}

        timeline = sorted(({"ts": v["ts"], "ref": k, "event": v["detail"]} for k, v in items.items()), key=lambda x: x["ts"])
        return {"incident": {"id": inc["id"], "service": svc, "metric": inc["metric"], "summary": inc["summary"]},
                "timeline": timeline, "items": items}

    # ---------------- heuristic hypotheses (also the offline fallback)
    def heuristic(self, inc: dict, bundle: dict) -> RCAOut:
        e = self.e
        svc = inc["service"]
        related = {svc} | downstream(svc)
        items = bundle["items"]
        cands: list[Hypothesis] = []

        def refs(pred) -> list[str]:
            return [k for k, v in items.items() if pred(k, v)]

        deploys = [k for k, v in items.items() if v["kind"] == "deploy" and k.split(":")[1].split("@")[0] in related]
        if deploys:
            logrefs = refs(lambda k, v: v["kind"] == "log" and "release" in v["detail"])
            mrefs = refs(lambda k, v: k.startswith(f"metric:{svc}."))
            cands.append(Hypothesis(
                category="bad_deploy", cause=f"A recent release ({items[deploys[0]]['detail']}) preceded onset on {svc}; "
                f"errors and latency began right after it shipped.",
                evidence_refs=deploys[:1] + logrefs[:2] + mrefs[:2], confidence=0.9 if logrefs else 0.75))
        mem = refs(lambda k, v: k == f"metric:{svc}.memory_pct")
        if mem:
            cands.append(Hypothesis(category="memory_leak", cause=f"Memory on {svc} grew steadily without a matching traffic or deploy change.",
                                    evidence_refs=mem + refs(lambda k, v: v["kind"] == "log" and ("heap" in v["detail"] or "OutOfMemory" in v["detail"]))[:2],
                                    confidence=0.8))
        disk = refs(lambda k, v: k == f"metric:{svc}.disk_pct")
        if disk:
            cands.append(Hypothesis(category="disk_full", cause=f"Disk on {svc} is filling; writes fail with 'No space left on device'.",
                                    evidence_refs=disk + refs(lambda k, v: v["kind"] == "log" and "space" in v["detail"])[:2],
                                    confidence=0.8))
        pool = refs(lambda k, v: v["kind"] == "log" and "connection pool" in v["detail"])
        if pool:
            cands.append(Hypothesis(category="db_pool_exhaustion", cause=f"{svc} exhausted its DB connection pool; requests queue and time out.",
                                    evidence_refs=pool[:2] + refs(lambda k, v: k == f"metric:{svc}.latency_p99")[:1], confidence=0.85))
        traces = [(k, v) for k, v in items.items() if v["kind"] == "trace"]
        if traces and not cands:
            k, v = traces[0]
            cands.append(Hypothesis(category="dependency_failure", cause=f"Slowest span points at a dependency: {v['detail']}.",
                                    evidence_refs=[k], confidence=0.45))
        rps = e.store.series(svc, "rps", 120)
        if len(rps) > 20 and rps[-1][1] > 1.6 * statistics.median(v for _, v in rps[:-5]):
            cands.append(Hypothesis(category="traffic_spike", cause=f"Request rate on {svc} is far above its median.",
                                    evidence_refs=[], confidence=0.5))
        cands.append(Hypothesis(category="unknown", cause="No single signal explains the incident.", evidence_refs=[], confidence=0.15))
        cands.sort(key=lambda h: -h.confidence)
        for h in cands:
            h.proposed_action = ACTION_FOR.get(h.category)
            h.proposed_fix = FIX_TEXT[h.category]
            h.prevention = PREVENT[h.category]
        n = len(bundle["timeline"])
        return RCAOut(hypotheses=cands[:3], reconstruction=f"Reconstructed {n} correlated events for {svc}; "
                                                         f"leading hypothesis: {cands[0].category}.")

    # ---------------- run
    def run(self, inc: dict) -> None:
        e = self.e
        iid = inc["id"]
        e.set_agent_state("rca", "working", iid)
        e.set_status(inc, "rca_investigating")
        sre_h = next((h for h in reversed(e.handoffs_for(iid)) if h["from_agent"] == "sre"), {"actions_taken": []})
        e.note(inc, "rca", "Reconstructing incident scenario")

        with e.step("rca", "reconstruct_scenario", iid):
            e.pause()
            bundle = self.build_bundle(inc, sre_h)
            e.emit("tool_call", "rca", iid, f"Reconstructed timeline with {len(bundle['timeline'])} events",
                   tool="reconstruct", timeline=bundle["timeline"][-12:])

        with e.step("rca", "hypothesise", iid):
            e.pause()
            user = json.dumps({"incident": bundle["incident"], "timeline": bundle["timeline"][-30:],
                               "evidence": {k: v["detail"] for k, v in bundle["items"].items()},
                               "sre_actions": sre_h.get("actions_taken", [])}, default=str)
            out, meta = e.llm.json(load_prompt("rca"), user, RCAOut, agent=self.name,
                                   fallback=lambda: self.heuristic(inc, bundle), max_tokens=2000)
            e.account(inc, self.name, meta)
            valid = set(bundle["items"])
            total = bad = 0
            for h in out.hypotheses:
                total += len(h.evidence_refs)
                kept = [r for r in h.evidence_refs if r in valid]
                bad += len(h.evidence_refs) - len(kept)
                h.evidence_refs = kept
                if h.proposed_action is None:
                    h.proposed_action = ACTION_FOR.get(h.category)
            out.hypotheses = sorted(out.hypotheses, key=lambda h: -h.confidence)[:3] or self.heuristic(inc, bundle).hypotheses
            inc["grounding"] = {"refs_total": total, "refs_invalid": bad}
            e.emit("llm", "rca", iid, f"Top hypothesis: {out.hypotheses[0].category} ({out.hypotheses[0].confidence:.2f})",
                   hypotheses=[h.model_dump() for h in out.hypotheses])

        with e.step("rca", "judge_report", iid):
            report = out.reconstruction + "\n" + "\n".join(
                f"- {h.category} ({h.confidence}): {h.cause} | fix: {h.proposed_fix} | evidence: {h.evidence_refs}"
                for h in out.hypotheses)

            def fb() -> JudgeOut:
                parts = [bool(out.hypotheses), all(h.evidence_refs for h in out.hypotheses[:1]),
                         all(len(h.proposed_fix) > 20 for h in out.hypotheses), all(h.prevention for h in out.hypotheses),
                         bool(out.reconstruction)]
                return JudgeOut(score=round(1 + 4 * sum(parts) / len(parts), 2), rationale="heuristic rubric")
            j, jm = e.llm.json(load_prompt("judge"), report, JudgeOut, agent="judge", fallback=fb, max_tokens=300)
            e.account(inc, "judge", jm)
            inc["rca_judge"] = float(j.score)

        evidence = [Evidence(kind=v["kind"], ref=k, detail=v["detail"]) for k, v in list(bundle["items"].items())[:12]]
        top = out.hypotheses[0]
        h = Handoff(
            incident_id=iid, from_agent="rca", to_agent="human", severity=inc["severity"], trigger=Trigger(**inc["trigger"]),
            summary=out.reconstruction or f"Leading hypothesis: {top.category}", evidence=evidence or
            [Evidence(kind="action", ref="action:0", detail="n/a")],
            actions_taken=[f"Reconstructed {len(bundle['timeline'])} timeline events", "Ranked hypotheses against evidence"],
            hypotheses=out.hypotheses, confidence=top.confidence, status="needs_human")
        inc["hypotheses"] = [x.model_dump() for x in out.hypotheses]
        inc["reconstruction"] = out.reconstruction
        inc["rca_done_at"] = time.time()
        e.send_handoff(inc, h)
        e.set_status(inc, "awaiting_human")
        e.note(inc, "rca", f"Forwarded to human: top hypothesis {top.category}")
        e.emit("human_needed", "human", iid, f"{iid} needs review: {top.category} ({top.confidence:.2f})")
        e.set_agent_state("rca", "idle", iid)
        e.set_agent_state("human", "waiting", iid)

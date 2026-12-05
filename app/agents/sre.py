"""SRE agent: runbook lookup (RAG) -> remediate -> debug -> transient recheck -> escalate to RCA."""
from __future__ import annotations

import time

from ..config import load_prompt
from .handoff import Evidence, Handoff, RunbookChoice, RunbookMatch, Trigger


class SREAgent:
    name = "sre"
    RECOVERY_WATCH_S = 8  # how long to wait for a self-healing metric before escalating

    def __init__(self, engine):
        self.e = engine

    def run(self, inc: dict) -> None:
        e = self.e
        iid, svc, metric = inc["id"], inc["service"], inc["metric"]
        e.set_agent_state("sre", "working", iid)
        inc["ack_at"] = time.time()
        e.set_status(inc, "sre_investigating")
        e.note(inc, "sre", "Acknowledged incident, searching runbook")
        actions: list[str] = []
        evidence: list[Evidence] = []

        # 1. runbook search (RAG)
        with e.step("sre", "runbook_search", iid):
            e.pause()
            logs = e.store.recent_logs(svc, 30, {"WARN", "ERROR"})
            query = f"{svc} {metric} " + " ".join(sorted({l["body"] for l in logs}))[:300]
            hits = e.retriever.search(query, k=5, kind="runbook")
            e.emit("rag", "sre", iid, f"Retrieved {len(hits)} runbook passages",
                   query=query, results=[{"source": h["source"], "score": h["score"], "title": h["title"]} for h in hits])
            cands = {c["id"]: c for c in e.runbook.match_candidates(svc, metric)}
            score = {h["meta"].get("runbook_id"): h["score"] for h in hits}
            gated = [RunbookMatch(runbook_id=i, title=c["title"], score=score.get(i, 0.0), action=c["action"])
                     for i, c in cands.items()]
            gated.sort(key=lambda m: -m.score)
            for m in gated:
                evidence.append(Evidence(kind="runbook", ref=f"runbook:{m.runbook_id}",
                                         detail=f"{m.title} (score {m.score}) -> {m.action}"))

        selected: RunbookMatch | None = None
        if gated:
            def fallback() -> RunbookChoice:
                return RunbookChoice(selected_id=gated[0].runbook_id, confidence=0.7 + min(0.25, gated[0].score),
                                     reasoning="Top runbook entry for this service and metric.")
            user = (f"Incident: {inc['summary']}\nRecent logs: {[l['body'] for l in logs[-5:]]}\nCandidates:\n" +
                    "\n".join(f"- {m.runbook_id}: {m.title}\n  {cands[m.runbook_id]['body'][:300]}" for m in gated))
            choice, meta = e.llm.json(load_prompt("sre"), user, RunbookChoice, agent=self.name, fallback=fallback)
            e.account(inc, self.name, meta)
            e.emit("llm", "sre", iid, f"Runbook decision: {choice.selected_id or 'no match'}",
                   reasoning=choice.reasoning, confidence=choice.confidence)
            selected = next((m for m in gated if m.runbook_id == choice.selected_id), None)
        inc["runbook_hit"] = selected is not None
        inc["runbook_id"] = selected.runbook_id if selected else None

        # 2a. runbook fix
        if selected:
            with e.step("sre", "apply_runbook_fix", iid):
                e.pause()
                res = e.execute_action(inc, "sre", svc, selected.action)
                actions.append(f"Runbook {selected.runbook_id}: {res['detail']}")
                healthy = e.verify(svc)
                actions.append("Verification: service healthy" if healthy else "Verification FAILED: still unhealthy")
            inc["sre_action"] = selected.action
            inc["verified"] = healthy
            if healthy:
                e.resolve(inc, "sre_runbook", f"Resolved via runbook {selected.runbook_id} ({selected.action})")
                return
        else:
            # 2b. debug from logs using whitelisted rules
            with e.step("sre", "debug_logs", iid):
                e.pause()
                logs = e.store.recent_logs(svc, 40, {"WARN", "ERROR"})
                e.emit("tool_call", "sre", iid, f"query_logs(service={svc}, level>=WARN) -> {len(logs)} lines",
                       tool="query_logs", lines=[l["body"] for l in logs[-5:]])
                rule = next((r for r in e.debug_rules if any(r["signature"] in l["body"] for l in logs)), None)
                for l in logs[-2:]:
                    evidence.append(Evidence(kind="log", ref=f"log:{l['id']}", detail=f"{l['severity']} {l['body']}"))
            if rule:
                with e.step("sre", "apply_debug_fix", iid):
                    res = e.execute_action(inc, "sre", svc, rule["action"])
                    actions.append(f"Debug rule '{rule['signature']}': {res['detail']}")
                    healthy = e.verify(svc)
                    actions.append("Verification: service healthy" if healthy else "Verification FAILED")
                inc["sre_action"] = rule["action"]
                inc["verified"] = healthy
                if healthy:
                    e.resolve(inc, "sre_debug", f"Resolved by debugging logs ({rule['action']})")
                    return
            else:
                actions.append("No matching runbook and no safe debug rule for observed logs")

        # 3. maybe it healed on its own
        with e.step("sre", "watch_recovery", iid):
            for _ in range(self.RECOVERY_WATCH_S):  # poll once per second for a short window
                e.wait(1.0)
                if e.is_below_warn(svc, metric):
                    actions.append("Metric recovered on its own: transient, no action required")
                    e.resolve(inc, "transient", "Closed as transient: metric recovered without intervention")
                    return

        # 4. escalate to RCA
        e.note(inc, "sre", "Could not resolve; escalating to RCA")
        trig = inc["trigger"]
        h = Handoff(
            incident_id=iid, from_agent="sre", to_agent="rca", severity=inc["severity"],
            trigger=Trigger(**trig), summary=f"SRE could not resolve {svc} {metric} incident: " + "; ".join(actions),
            evidence=evidence or [Evidence(kind="action", ref="action:0", detail="no additional evidence")],
            actions_taken=actions, runbook_matches=gated, confidence=0.4, status="unresolved")
        e.send_handoff(inc, h)
        inc["escalated_to_rca"] = True
        e.save(inc)
        e.set_agent_state("sre", "idle", iid)

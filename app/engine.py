"""Engine: owns the simulation loop, telemetry, agents, incidents and the human-in-the-loop review."""
from __future__ import annotations

import math
import threading
import time
import traceback
from contextlib import contextmanager
from pathlib import Path

from opentelemetry.trace import set_span_in_context

from .agents.handoff import Handoff
from .agents.observability import OPEN, ObservabilityAgent
from .agents.rca import RCAAgent
from .agents.sre import SREAgent
from .config import Settings, load_yaml
from .db import DocStore
from .events import EventBus
from .llm import LLMClient
from .otel.pipeline import Telemetry, TelemetryStore
from .rag.chatbot import Chatbot
from .rag.retriever import Retriever
from .rag.runbook import RunbookManager
from .synthetic.scenarios import SCENARIOS
from .synthetic.world import SERVICES, World

AGENTS = ["observability", "sre", "rca", "human"]


class Engine:
    def __init__(self, settings: Settings | None = None, llm: LLMClient | None = None, sync: bool = False):
        self.s = settings or Settings.from_env()
        self.sync = sync
        self.llm = llm or LLMClient(self.s)
        self.lock = threading.RLock()
        self.bus = EventBus()
        self.db = DocStore(self.s.db_path)
        self.store = TelemetryStore()
        self.world = World(self.s.seed)
        self.telemetry = Telemetry(self.store, lambda: self.world.snapshot(), self.s.otlp_endpoint)
        self.thresholds = load_yaml("thresholds.yaml", self.s.root)
        self.debug_rules = load_yaml("debug_rules.yaml", self.s.root)["rules"]
        self.runbook = RunbookManager(self.s.runbook_dir)
        self.retriever = Retriever(self.runbook, Path(self.s.runbook_dir) / "incidents")
        self.chatbot = Chatbot(self)
        self.incidents: dict[str, dict] = {}
        self.step_log: list[dict] = []
        self.handoff_attempts = 0
        self.handoff_ok = 0
        self.agent_state = {a: {"state": "idle", "incident": None} for a in AGENTS}
        self.roots: dict[str, object] = {}
        self.obs = ObservabilityAgent(self)
        self.sre = SREAgent(self)
        self.rca = RCAAgent(self)
        self._n = 0
        self._rn = 0
        self.running = False
        self._thread: threading.Thread | None = None
        self.last_trace: str | None = None

    # ------------------------------------------------------------------ loop
    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="sim-loop")
        self._thread.start()

    def stop(self) -> None:
        self.running = False
        self.telemetry.shutdown()

    def _loop(self) -> None:
        while self.running:
            t0 = time.time()
            try:
                self.tick()
            except Exception:
                traceback.print_exc()
            time.sleep(max(0.0, self.s.tick_seconds - (time.time() - t0)))

    def _advance(self) -> None:
        """Step the world once and push the telemetry through the OTel pipeline."""
        with self.lock:
            out = self.world.step()
            self.telemetry.collect(out.ts)
            trace_ids = self._emit_traces(out)
            for svc, sev, body in out.logs:
                self.store.add_log(svc, sev, body, trace_ids[0] if trace_ids else None, out.ts)
            self.bus.publish("metrics", tick=self.world.tick, data=self.world.snapshot())

    def _emit_traces(self, out) -> list[str]:
        t0, ids = out.ts, []
        tel = self.telemetry
        for req in out.requests:
            d, e = req["dur"], req["err"]
            g0 = t0
            o0 = g0 + d["gateway"] / 2
            p0 = o0 + d["orders"] / 2
            db0 = p0 + d["payments"] / 2
            db1 = db0 + d["db"]
            p1 = db1 + d["payments"] / 2
            i0, i1 = p1, p1 + d["inventory"]
            o1 = i1 + d["orders"] / 2
            g1 = o1 + d["gateway"] / 2
            root = tel.span("GET /checkout", "gateway", g0, g1, error=e["gateway"])
            ids.append(format(root.get_span_context().trace_id, "032x"))
            so = tel.span("orders.create_order", "orders", o0, o1, root, e["orders"])
            sp = tel.span("payments.charge", "payments", p0, p1, so, e["payments"])
            tel.span("db.query", "db", db0, db1, sp, e["db"])
            tel.span("inventory.reserve", "inventory", i0, i1, so, e["inventory"])
        return ids

    def tick(self) -> list[str]:
        """One simulation tick + detection. Returns ids of newly opened incidents."""
        with self.lock:
            self._advance()
            breaches = self.obs.check()
            for b in breaches:  # reserve the service so the next tick cannot double-open
                self.obs.cooldown_until[b["service"]] = self.world.tick + 1
        return [self._open_incident(b) for b in breaches]

    def wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        if self.sync:
            for _ in range(math.ceil(seconds / self.s.tick_seconds)):
                self._advance()
        else:
            time.sleep(seconds)

    def pause(self) -> None:
        self.wait(self.s.step_delay)

    # ------------------------------------------------------------------ events & helpers
    def emit(self, type: str, agent: str, incident_id: str | None, message: str, **data) -> None:
        self.bus.publish(type, agent=agent, incident_id=incident_id, message=message, data=data)

    def set_agent_state(self, agent: str, state: str, incident_id: str | None = None) -> None:
        self.agent_state[agent] = {"state": state, "incident": incident_id}
        self.bus.publish("agent_state", agent=agent, state=state, incident_id=incident_id, message=f"{agent} {state}")

    @contextmanager
    def step(self, agent: str, name: str, incident_id: str):
        root = self.roots.get(incident_id)
        sp = self.telemetry.tracer.start_span(
            f"{agent}.{name}", context=set_span_in_context(root) if root else None,
            attributes={"service.name": f"agent.{agent}", "incident.id": incident_id})
        self.emit("step", agent, incident_id, f"{agent}: {name}", status="running", step=name)
        t0 = time.time()
        try:
            yield
        finally:
            ms = (time.time() - t0) * 1000
            sp.end()
            self.step_log.append({"agent": agent, "step": name, "ms": ms, "incident_id": incident_id, "ts": time.time()})
            self.emit("step", agent, incident_id, f"{agent}: {name} done ({ms:.0f}ms)", status="done", step=name, ms=ms)

    def account(self, inc: dict, agent: str, meta: dict) -> None:
        u = inc.setdefault("usage", {}).setdefault(agent, {"calls": 0, "tokens": 0, "cost": 0.0})
        u["calls"] += 1
        u["tokens"] += meta["prompt_tokens"] + meta["completion_tokens"]
        u["cost"] += meta["cost"]

    def note(self, inc: dict, agent: str, text: str) -> None:
        inc["timeline"].append({"ts": time.time(), "agent": agent, "text": text})
        self.save(inc)

    def save(self, inc: dict) -> None:
        self.db.put("incidents", inc["id"], inc)

    def set_status(self, inc: dict, status: str) -> None:
        inc["status"] = status
        self.save(inc)
        self.bus.publish("incident", incident_id=inc["id"], status=status, message=f"{inc['id']} -> {status}",
                         agent="system", data={"service": inc["service"], "metric": inc["metric"]})

    def handoffs_for(self, incident_id: str) -> list[dict]:
        return [h for h in self.db.all("handoffs") if h["incident_id"] == incident_id]

    def send_handoff(self, inc: dict, h: Handoff) -> Handoff:
        self.handoff_attempts += 1
        root = self.roots.get(inc["id"])
        sp = self.telemetry.tracer.start_span(
            f"handoff {h.from_agent}->{h.to_agent}", context=set_span_in_context(root) if root else None,
            attributes={"service.name": f"agent.{h.from_agent}", "incident.id": inc["id"], "handoff.id": h.handoff_id,
                        "handoff.to": h.to_agent})
        h.trace_id = format(sp.get_span_context().trace_id, "032x")
        sp.set_attribute("handoff.completeness", h.completeness())
        sp.end()
        self.db.put("handoffs", h.handoff_id, h.model_dump())
        self.handoff_ok += 1
        inc.setdefault("handoff_ids", []).append(h.handoff_id)
        inc["completeness"] = inc.get("completeness", []) + [h.completeness()]
        self.note(inc, h.from_agent, f"Handoff {h.handoff_id} -> {h.to_agent}")
        self.bus.publish("handoff", agent=h.from_agent, incident_id=inc["id"], to=h.to_agent,
                         message=f"Handoff {h.from_agent} -> {h.to_agent}: {h.summary[:140]}", data=h.model_dump())
        self.set_agent_state(h.to_agent if h.to_agent != "human" else "human", "working" if h.to_agent != "human" else "waiting", inc["id"])
        return h

    # ------------------------------------------------------------------ actions
    def is_healthy(self, service: str) -> bool:
        for m, cfg in self.thresholds["metrics"].items():
            s = self.store.series(service, m, 2)
            if s and any(v >= cfg["crit"] for _, v in s):
                return False
        return True

    def is_below_warn(self, service: str, metric: str) -> bool:
        s = self.store.series(service, metric, 2)
        return bool(s) and all(v < self.thresholds["metrics"][metric]["warn"] for _, v in s)

    def execute_action(self, inc: dict, agent: str, service: str, action: str) -> dict:
        with self.lock:
            res = self.world.apply_action(service, action)
        self.emit("tool_call", agent, inc["id"], f"{action}({service}) -> {res['detail']}", tool=action, result=res)
        inc.setdefault("actions", []).append({"agent": agent, "action": action, "service": service,
                                              "fixed": res["fixed"], "ts": time.time()})
        self.save(inc)
        return res

    def verify(self, service: str, seconds: float = 4.0) -> bool:
        self.wait(seconds)
        return self.is_healthy(service)

    def resolve(self, inc: dict, by: str, text: str) -> None:
        inc["resolved_at"] = time.time()
        inc["resolved_by"] = by
        self.obs.cooldown_until[inc["service"]] = self.world.tick + self.thresholds["cooldown_ticks"]
        self.note(inc, "sre" if by.startswith("sre") or by == "transient" else "human", text)
        self.set_status(inc, "closed_transient" if by == "transient" else "resolved")
        self.emit("resolved", "sre" if by != "human" else "human", inc["id"], text, resolved_by=by)
        for a in AGENTS:
            if self.agent_state[a]["incident"] == inc["id"]:
                self.set_agent_state(a, "idle", None)
        if by != "transient":  # transient blips are noise, not knowledge
            self._index_resolved(inc)

    def _index_resolved(self, inc: dict) -> None:
        text = (f"Resolved incident {inc['id']} on {inc['service']} metric {inc['metric']}. {inc['summary']} "
                f"Resolution: {inc.get('resolved_by')} action {inc.get('sre_action') or (inc.get('human') or {}).get('action')}. "
                + (f"Root cause: {inc['hypotheses'][0]['cause']}" if inc.get("hypotheses") else ""))
        self.retriever.add_incident_doc(inc["id"], f"{inc['id']} {inc['service']} {inc['metric']}", text)

    # ------------------------------------------------------------------ incidents
    def inject(self, name: str) -> dict:
        sc = SCENARIOS[name]
        with self.lock:
            fault = self.world.inject(sc.fault_kind, sc.service, sc.duration, scenario=name)
            if sc.false_positive:
                expected = "transient"
            elif any(c["action"] == sc.expected_action for c in self.runbook.match_candidates(sc.service, sc.metric)):
                expected = "sre_runbook"
            elif sc.debug_signature and any(r["signature"] == sc.debug_signature and r["action"] == sc.expected_action
                                            for r in self.debug_rules):
                expected = "sre_debug"
            else:
                expected = "rca"
            self._rn += 1
            run = {"id": f"run-{self._rn}", "scenario": name, "service": sc.service, "metric": sc.metric,
                   "injected_at": time.time(), "fault_id": fault.id, "expected_resolution": expected,
                   "root_cause": sc.root_cause, "expected_action": sc.expected_action,
                   "false_positive": sc.false_positive, "incident_id": None}
            self.db.put("scenario_runs", run["id"], run)
        self.bus.publish("scenario", agent="system", incident_id=None, message=f"Injected scenario: {sc.title}", data=run)
        return run

    def _link_run(self, inc: dict) -> None:
        """Attach the incident to the injected scenario that caused it (for ground-truth KPIs)."""
        from .synthetic.world import downstream
        for run in reversed(self.db.all("scenario_runs")):
            if run["incident_id"] is None and (run["service"] == inc["service"]
                                               or run["service"] in downstream(inc["service"])):
                run["incident_id"] = inc["id"]
                self.db.put("scenario_runs", run["id"], run)
                inc["scenario"] = run["scenario"]
                inc["injected_at"] = run["injected_at"]
                inc["ground_truth"] = {k: run[k] for k in ("root_cause", "expected_action",
                                                           "expected_resolution", "false_positive")}
                return

    def _open_incident(self, b: dict) -> str:
        self._n += 1
        iid = f"INC-{self._n:04d}"
        now = time.time()
        inc = {
            "id": iid, "service": b["service"], "metric": b["metric"], "status": "detected", "severity": "warning",
            "detected_at": now, "ack_at": None, "resolved_at": None, "resolved_by": None, "scenario": None,
            "injected_at": None, "ground_truth": None, "trigger": {
                "metric": b["metric"], "service": b["service"], "value": round(b["value"], 2),
                "threshold": b["threshold"], "sustained_ticks": b["sustained"]},
            "summary": "", "timeline": [], "handoff_ids": [], "escalated_to_rca": False, "runbook_hit": None,
            "hypotheses": [], "human": None, "usage": {},
        }
        self._link_run(inc)
        self.incidents[iid] = inc
        root = self.telemetry.start_span("incident.open", f"agent.observability", incident_id=iid)
        root.end()
        self.roots[iid] = root
        self.set_agent_state("observability", "working", iid)
        self.set_status(inc, "detected")
        self.emit("step", "observability", iid, f"Threshold breach: {b['service']} {b['metric']}={b['value']:.1f} "
                  f">= {b['threshold']} for {b['sustained']} ticks", status="done", step="threshold_check")
        try:
            h = self.obs.build_handoff(inc, b)
            inc["severity"] = h.severity
            inc["summary"] = h.summary
            self.send_handoff(inc, h)
        except Exception:
            traceback.print_exc()
        self.set_agent_state("observability", "idle", None)
        if self.sync:
            self.run_pipeline(iid)
        else:
            threading.Thread(target=self.run_pipeline, args=(iid,), daemon=True, name=f"pipeline-{iid}").start()
        return iid

    def run_pipeline(self, iid: str) -> None:
        inc = self.incidents[iid]
        try:
            self.sre.run(inc)
            if inc["status"] == "sre_investigating" and inc["escalated_to_rca"]:
                self.rca.run(inc)
        except Exception as ex:
            traceback.print_exc()
            self.note(inc, "system", f"Pipeline error: {type(ex).__name__}: {ex}")
            self.set_status(inc, "error")
            for a in AGENTS:
                self.set_agent_state(a, "idle", None)

    # ------------------------------------------------------------------ human in the loop
    def review(self, iid: str, decision: str, hypothesis_index: int = 0, notes: str = "",
               execute: bool = True, runbook_entry: dict | None = None) -> dict:
        inc = self.incidents.get(iid)
        if not inc:
            raise KeyError(iid)
        if inc["status"] != "awaiting_human":
            raise ValueError(f"{iid} is not awaiting review (status={inc['status']})")
        if decision not in ("approve", "reject"):
            raise ValueError("decision must be approve or reject")
        now = time.time()
        human = {"decision": decision, "notes": notes, "reviewed_at": now,
                 "turnaround_s": now - inc.get("rca_done_at", now), "executed": False, "hypothesis_index": hypothesis_index}
        if runbook_entry:  # validate before mutating anything
            rb = self.runbook.add(runbook_entry, source="human")
            self.retriever.reindex()
            human["runbook_added"] = rb["id"]
            self.emit("human", "human", iid, f"Runbook updated: {rb['title']} ({rb['action']})", runbook_id=rb["id"])
        inc["human"] = human
        if decision == "approve":
            hyps = inc["hypotheses"]
            chosen = hyps[min(max(hypothesis_index, 0), len(hyps) - 1)]
            human["chosen_category"] = chosen["category"]
            human["action"] = chosen.get("proposed_action")
            ok = True
            if execute and chosen.get("proposed_action"):
                self.execute_action(inc, "human", inc["service"], chosen["proposed_action"])
                human["executed"] = True
                ok = self.verify(inc["service"])
                human["verified"] = ok
            self.emit("human", "human", iid, f"Approved hypothesis: {chosen['category']}"
                      + (" and executed fix" if human["executed"] else ""), notes=notes)
            self.resolve(inc, "human", f"Human approved '{chosen['category']}'" + (", fix verified" if ok and human["executed"] else ""))
        else:
            self.emit("human", "human", iid, "Rejected RCA hypotheses", notes=notes)
            self.obs.cooldown_until[inc["service"]] = self.world.tick + self.thresholds["cooldown_ticks"]
            self.note(inc, "human", f"Human rejected the RCA. {notes}")
            self.set_status(inc, "rejected")
            self.set_agent_state("human", "idle", None)
        self.save(inc)
        return inc

    # ------------------------------------------------------------------ reset
    def reset(self) -> None:
        with self.lock:
            self.world = World(self.s.seed)
            self.store.clear()
            self.db.clear()
            self.bus.clear()
            self.incidents.clear()
            self.step_log.clear()
            self.llm.calls.clear()
            self.handoff_attempts = self.handoff_ok = 0
            self._n = self._rn = 0
            self.roots.clear()
            self.obs.reset()
            self.runbook.remove_human_entries()
            self.retriever.clear_dynamic()
            for a in AGENTS:
                self.agent_state[a] = {"state": "idle", "incident": None}
        self.bus.publish("reset", agent="system", incident_id=None, message="State reset")

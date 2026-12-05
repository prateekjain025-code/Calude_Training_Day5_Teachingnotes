"""KPI evaluation for the three agents (+ chatbot) in the system / process / quality categories.

Everything is computed from stored runs and the synthetic scenarios' ground truth, so
quality KPIs are measured, not asserted.
"""
from __future__ import annotations

import statistics

from .config import load_yaml


def _mean(xs: list[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return statistics.fmean(xs) if xs else None


def _ratio(n: float, d: float) -> float | None:
    return n / d if d else None


def _status(value: float | None, target: dict | None) -> str:
    if value is None or not target:
        return "na"
    ok = value >= target["target"] if target["dir"] == "min" else value <= target["target"]
    if ok:
        return "ok"
    near = value >= target["target"] * 0.8 if target["dir"] == "min" else value <= target["target"] * 1.25
    return "warn" if near else "bad"


def compute(engine) -> dict:
    targets = load_yaml("kpi_targets.yaml", engine.s.root)
    incs = list(engine.incidents.values())
    runs = engine.db.all("scenario_runs")
    chats = engine.db.all("chat_log")
    steps = engine.step_log
    resolved_or_closed = {"resolved", "closed_transient"}

    def kpi(agent: str, cat: str, key: str, label: str, value, unit: str = "", digits: int = 2) -> dict:
        v = None if value is None else round(value, digits)
        return {"category": cat, "key": key, "label": label, "value": v, "unit": unit,
                "target": targets.get(agent, {}).get(key), "status": _status(v, targets.get(agent, {}).get(key))}

    def cost_per_incident(agent: str) -> float | None:
        vals = [i["usage"][agent]["cost"] for i in incs if agent in i.get("usage", {})]
        return _mean(vals)

    def step_ms(agent: str) -> float | None:
        return _mean([s["ms"] for s in steps if s["agent"] == agent])

    out: dict[str, list[dict]] = {}

    # ------------------------------------------------------------- Observability
    real_runs = [r for r in runs if not r["false_positive"]]
    detected_real = [r for r in real_runs if r["incident_id"]]
    gt_incs = [i for i in incs if i.get("ground_truth")]
    tp = [i for i in gt_incs if not i["ground_truth"]["false_positive"]]
    fp = [i for i in incs if not i.get("ground_truth") or i["ground_truth"]["false_positive"]]
    mttd = [i["detected_at"] - i["injected_at"] for i in incs if i.get("injected_at")]
    comp_obs = [c for i in incs for c in i.get("completeness", [])[:1]]
    o = engine.obs
    obs_tok = _mean([i["usage"].get("observability", {}).get("tokens") for i in incs if "observability" in i.get("usage", {})])
    out["observability"] = [
        kpi("observability", "system", "detect_latency_ms", "Threshold check latency", _mean(o.check_ms), "ms", 3),
        kpi("observability", "system", "handoff_success", "Handoff success rate", _ratio(engine.handoff_ok, engine.handoff_attempts), "", 3),
        kpi("observability", "system", "tokens_per_incident", "Tokens / incident", obs_tok, "tok", 0),
        kpi("observability", "process", "mttd_s", "MTTD (inject → detect)", _mean(mttd), "s", 1),
        kpi("observability", "process", "handoff_completeness", "Handoff completeness", _mean(comp_obs), "", 3),
        kpi("observability", "process", "incidents_opened", "Incidents opened", float(len(incs)), "", 0),
        kpi("observability", "quality", "precision", "Detection precision", _ratio(len(tp), len(incs)), "", 3),
        kpi("observability", "quality", "recall", "Detection recall", _ratio(len(detected_real), len(real_runs)), "", 3),
        kpi("observability", "quality", "false_positive_rate", "False-positive rate", _ratio(len(fp), len(incs)), "", 3),
    ]

    # ------------------------------------------------------------- SRE
    sre_incs = [i for i in incs if i.get("ack_at")]
    mttr = [i["resolved_at"] - i["detected_at"] for i in incs if i.get("resolved_by", "") and i["resolved_by"].startswith("sre")]
    mtta = [i["ack_at"] - i["detected_at"] for i in sre_incs]
    runbook_decided = [i for i in sre_incs if i.get("runbook_hit") is not None]
    hits = [i for i in runbook_decided if i["runbook_hit"]]
    auto = [i for i in sre_incs if (i.get("resolved_by") or "").startswith("sre") or i.get("resolved_by") == "transient"]
    attempts = [i for i in sre_incs if i.get("verified") is not None]
    ok_fix = [i for i in attempts if i["verified"]]
    acted = [i for i in sre_incs if i.get("sre_action") and i.get("ground_truth") and i["ground_truth"]["expected_action"]]
    right = [i for i in acted if i["sre_action"] == i["ground_truth"]["expected_action"]]
    esc_eval = [i for i in sre_incs if i.get("ground_truth") and i["status"] not in ("sre_investigating", "detected")]
    esc_ok = [i for i in esc_eval if i["escalated_to_rca"] == (i["ground_truth"]["expected_resolution"] == "rca")]
    out["sre"] = [
        kpi("sre", "system", "step_latency_ms", "Avg step latency", step_ms("sre"), "ms", 0),
        kpi("sre", "system", "cost_per_incident", "LLM cost / incident", cost_per_incident("sre"), "$", 4),
        kpi("sre", "system", "tokens_per_incident", "Tokens / incident",
            _mean([i["usage"]["sre"]["tokens"] for i in incs if "sre" in i.get("usage", {})]), "tok", 0),
        kpi("sre", "process", "mtta_s", "MTTA (detect → ack)", _mean(mtta), "s", 2),
        kpi("sre", "process", "mttr_s", "MTTR (SRE-resolved)", _mean(mttr), "s", 1),
        kpi("sre", "process", "runbook_hit_rate", "Runbook hit rate", _ratio(len(hits), len(runbook_decided)), "", 3),
        kpi("sre", "process", "auto_resolution_rate", "Auto-resolution rate", _ratio(len(auto), len(sre_incs)), "", 3),
        kpi("sre", "quality", "remediation_success", "Remediation success", _ratio(len(ok_fix), len(attempts)), "", 3),
        kpi("sre", "quality", "runbook_action_accuracy", "Fix-action accuracy", _ratio(len(right), len(acted)), "", 3),
        kpi("sre", "quality", "escalation_correctness", "Escalation correctness", _ratio(len(esc_ok), len(esc_eval)), "", 3),
    ]

    # ------------------------------------------------------------- RCA
    rca_incs = [i for i in incs if i.get("hypotheses")]
    graded = [i for i in rca_incs if i.get("ground_truth")]
    top1 = [i for i in graded if i["hypotheses"][0]["category"] == i["ground_truth"]["root_cause"]]
    top3 = [i for i in graded if any(h["category"] == i["ground_truth"]["root_cause"] for h in i["hypotheses"][:3])]
    tot_refs = sum(i.get("grounding", {}).get("refs_total", 0) for i in rca_incs)
    bad_refs = sum(i.get("grounding", {}).get("refs_invalid", 0) for i in rca_incs)
    turn = [i["human"]["turnaround_s"] for i in rca_incs if i.get("human")]
    added = sum(1 for i in incs if (i.get("human") or {}).get("runbook_added"))
    rca_comp = [i["completeness"][-1] for i in rca_incs if i.get("completeness")]
    out["rca"] = [
        kpi("rca", "system", "step_latency_ms", "Avg step latency", step_ms("rca"), "ms", 0),
        kpi("rca", "system", "cost_per_incident", "LLM cost / incident", cost_per_incident("rca"), "$", 4),
        kpi("rca", "system", "tokens_per_incident", "Tokens / incident",
            _mean([i["usage"]["rca"]["tokens"] for i in rca_incs if "rca" in i.get("usage", {})]), "tok", 0),
        kpi("rca", "process", "hitl_turnaround_s", "Human turnaround", _mean(turn), "s", 1),
        kpi("rca", "process", "handoff_completeness", "Handoff completeness", _mean(rca_comp), "", 3),
        kpi("rca", "process", "runbook_growth", "Runbook entries added", float(added), "", 0),
        kpi("rca", "quality", "top1_accuracy", "Top-1 root-cause accuracy", _ratio(len(top1), len(graded)), "", 3),
        kpi("rca", "quality", "top3_accuracy", "Top-3 root-cause accuracy", _ratio(len(top3), len(graded)), "", 3),
        kpi("rca", "quality", "judge_score", "LLM-judge score (1-5)", _mean([i.get("rca_judge") for i in rca_incs]), "", 2),
        kpi("rca", "quality", "hallucination_rate", "Ungrounded evidence refs", _ratio(bad_refs, tot_refs) if tot_refs else (0.0 if rca_incs else None), "", 3),
    ]

    # ------------------------------------------------------------- Chatbot
    cu = engine.llm.usage("chatbot")
    out["chatbot"] = [
        kpi("chatbot", "system", "queries", "Queries answered", float(len(chats)), "", 0),
        kpi("chatbot", "system", "cost", "LLM cost (chat)", cu["cost"], "$", 4),
        kpi("chatbot", "quality", "groundedness", "Groundedness (lexical)", _mean([c["groundedness"] for c in chats]), "", 3),
        kpi("chatbot", "quality", "citation_rate", "Citation rate", _ratio(sum(1 for c in chats if c["cited"]), len(chats)), "", 3),
    ]
    return {"mode": engine.llm.mode, "model": engine.s.model, "incidents": len(incs), "agents": out}

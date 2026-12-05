import pytest
from pydantic import ValidationError

from app import kpi
from app.agents.handoff import Evidence, Handoff, Hypothesis, Trigger
from app.config import Settings
from app.llm import LLMClient, LLMConfigError
from tests.conftest import run_until_incident, warm_up


def _trigger():
    return Trigger(metric="latency_p99", service="payments", value=1500, threshold=1000, sustained_ticks=3)


def test_handoff_validates_and_scores_completeness():
    h = Handoff(incident_id="INC-1", from_agent="rca", to_agent="human", trigger=_trigger(), summary="x",
                evidence=[Evidence(kind="log", ref="log:1", detail="d")], actions_taken=["a"], trace_id="t",
                hypotheses=[Hypothesis(category="bad_deploy", cause="c", proposed_fix="roll back now please")])
    assert h.completeness() == 1.0
    sparse = Handoff(incident_id="INC-1", from_agent="rca", to_agent="human", trigger=_trigger(), summary="")
    assert sparse.completeness() < 0.5


def test_handoff_rejects_bad_values():
    with pytest.raises(ValidationError):
        Handoff(incident_id="x", from_agent="sre", to_agent="rca", trigger=_trigger(), summary="s", severity="boom")
    with pytest.raises(ValidationError):
        Hypothesis(category="aliens", cause="c")


def test_missing_api_key_fails_fast_with_clear_message():
    with pytest.raises(LLMConfigError, match="OPENROUTER_API_KEY"):
        LLMClient(Settings(api_key="your_key_here", mock=False))


def test_kpis_computed_from_runs(engine):
    warm_up(engine)
    for sc in ("memory_leak", "bad_deploy"):
        engine.inject(sc)
        inc = run_until_incident(engine)
        if inc["status"] == "awaiting_human":
            engine.review(inc["id"], "approve", 0, execute=True)
        warm_up(engine, 12)
    engine.chatbot.answer("How do I fix orders memory leak?")
    r = kpi.compute(engine)
    flat = {(a, k["key"]): k for a, ks in r["agents"].items() for k in ks}
    assert flat[("observability", "recall")]["value"] == 1.0
    assert flat[("observability", "precision")]["value"] == 1.0
    assert flat[("sre", "runbook_hit_rate")]["value"] == 0.5
    assert flat[("rca", "top1_accuracy")]["value"] == 1.0
    assert flat[("rca", "hallucination_rate")]["value"] == 0.0
    assert flat[("chatbot", "citation_rate")]["value"] == 1.0
    assert all(k["category"] in ("system", "process", "quality") for ks in r["agents"].values() for k in ks)


def test_chatbot_cites_runbook(engine):
    out = engine.chatbot.answer("orders connection pool exhausted timeouts what to do")
    assert out["sources"][0]["source"] == "runbook:rb-orders-db-pool"
    assert "[runbook:rb-orders-db-pool]" in out["answer"]

from app.synthetic.world import World
from tests.conftest import run_until_incident, warm_up


def test_no_incident_on_healthy_system(engine):
    warm_up(engine, 40)
    assert engine.incidents == {}


def test_threshold_detection_opens_incident_with_handoff(engine):
    warm_up(engine)
    engine.inject("memory_leak")
    inc = run_until_incident(engine)
    assert inc["service"] == "orders" and inc["metric"] == "memory_pct"
    assert inc["trigger"]["sustained_ticks"] >= engine.thresholds["sustain_ticks"]
    first = engine.handoffs_for(inc["id"])[0]
    assert first["from_agent"] == "observability" and first["to_agent"] == "sre"
    assert first["evidence"] and first["trace_id"]


def test_runbook_hit_resolved_by_sre(engine):
    warm_up(engine)
    engine.inject("memory_leak")
    inc = run_until_incident(engine)
    assert inc["runbook_hit"] is True
    assert inc["resolved_by"] == "sre_runbook" and inc["status"] == "resolved"
    assert not inc["escalated_to_rca"]


def test_runbook_miss_debugged_by_sre(engine):
    warm_up(engine)
    engine.inject("disk_full")
    inc = run_until_incident(engine)
    assert inc["runbook_hit"] is False
    assert inc["resolved_by"] == "sre_debug"
    assert inc["sre_action"] == "clear_disk"


def test_transient_spike_closed_without_rca(engine):
    warm_up(engine)
    engine.inject("transient_spike")
    inc = run_until_incident(engine)
    assert inc["status"] == "closed_transient" and inc["resolved_by"] == "transient"
    assert not inc["escalated_to_rca"]


def test_bad_deploy_goes_to_rca_then_human_and_runbook_learns(engine):
    warm_up(engine)
    engine.inject("bad_deploy")
    inc = run_until_incident(engine)
    assert inc["status"] == "awaiting_human" and inc["escalated_to_rca"]
    assert inc["hypotheses"][0]["category"] == "bad_deploy"
    hops = [(h["from_agent"], h["to_agent"]) for h in engine.handoffs_for(inc["id"])]
    assert hops == [("observability", "sre"), ("sre", "rca"), ("rca", "human")]
    # every cited evidence ref must exist in the reconstructed bundle
    assert inc["grounding"]["refs_invalid"] == 0

    entry = {"title": "Payments bad deploy: roll back", "service": "payments", "metric": "latency_p99",
             "action": "rollback", "tags": ["deploy", "rollback", "latency"], "body": "Roll back the latest release."}
    engine.review(inc["id"], "approve", 0, "looks right", execute=True, runbook_entry=entry)
    assert engine.incidents[inc["id"]]["status"] == "resolved"
    assert engine.incidents[inc["id"]]["resolved_by"] == "human"

    # learning loop: same incident again is now handled by the SRE agent alone
    warm_up(engine, 12)
    engine.inject("bad_deploy")
    inc2 = run_until_incident(engine)
    assert inc2["runbook_hit"] is True and inc2["resolved_by"] == "sre_runbook"


def test_review_rejects_wrong_state(engine):
    warm_up(engine)
    engine.inject("memory_leak")
    inc = run_until_incident(engine)
    try:
        engine.review(inc["id"], "approve")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_world_wrong_action_has_no_effect():
    w = World(seed=1)
    w.inject("bad_deploy", "payments")
    res = w.apply_action("payments", "restart")
    assert res["applied"] and res["fixed"] == []
    assert w.apply_action("payments", "rollback")["fixed"]


def test_downstream_incident_does_not_mask_independent_resource_fault(engine):
    """A payments incident awaiting a human must not hide an unrelated orders memory leak."""
    warm_up(engine)
    engine.inject("bad_deploy")
    first = run_until_incident(engine)
    assert first["service"] == "payments" and first["status"] == "awaiting_human"
    engine.inject("memory_leak")
    second = run_until_incident(engine)
    assert (second["service"], second["metric"]) == ("orders", "memory_pct")

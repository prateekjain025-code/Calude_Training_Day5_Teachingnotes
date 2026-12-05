"""Synthetic incident scenarios with ground truth, used for both demo and KPI evaluation."""
from __future__ import annotations

from dataclasses import dataclass, asdict


@dataclass(frozen=True)
class Scenario:
    name: str
    title: str
    description: str
    fault_kind: str
    service: str
    metric: str                 # primary metric expected to breach
    root_cause: str             # ground-truth RCA category
    expected_action: str | None  # the correct remediation (None = nothing to do)
    duration: int | None = None  # self-healing length in ticks
    false_positive: bool = False
    debug_signature: str | None = None  # log line the SRE can debug from


SCENARIOS: dict[str, Scenario] = {s.name: s for s in [
    Scenario("memory_leak", "Orders memory leak",
             "Heap usage on orders climbs steadily. A runbook fix (restart) exists.",
             "memory_leak", "orders", "memory_pct", "memory_leak", "restart"),
    Scenario("db_pool_exhaustion", "Orders DB pool exhaustion",
             "Connections to the DB run out; orders latency explodes. A runbook fix exists.",
             "db_pool", "orders", "latency_p99", "db_pool_exhaustion", "increase_pool"),
    Scenario("disk_full", "Payments log volume full",
             "Disk fills on payments. No runbook entry, but the SRE can debug it from logs.",
             "disk_full", "payments", "disk_pct", "disk_full", "clear_disk",
             debug_signature="No space left on device"),
    Scenario("bad_deploy", "Payments bad deploy",
             "A release breaks payments and cascades latency upstream. Needs RCA and a human.",
             "bad_deploy", "payments", "latency_p99", "bad_deploy", "rollback"),
    Scenario("transient_spike", "Gateway transient spike",
             "A short latency blip that heals on its own. Tests false-positive handling.",
             "transient_spike", "gateway", "latency_p99", "unknown", None, duration=5, false_positive=True),
]}


def list_scenarios() -> list[dict]:
    return [asdict(s) for s in SCENARIOS.values()]

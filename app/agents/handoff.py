"""Structured, validated handoff objects passed Observability -> SRE -> RCA -> Human."""
from __future__ import annotations

import time
import uuid
from typing import Literal, Optional

from pydantic import BaseModel, Field

Agent = Literal["observability", "sre", "rca"]
Category = Literal["bad_deploy", "memory_leak", "disk_full", "db_pool_exhaustion",
                   "dependency_failure", "traffic_spike", "unknown"]
Action = Literal["restart", "rollback", "clear_disk", "increase_pool"]


class Trigger(BaseModel):
    metric: str
    service: str
    value: float
    threshold: float
    sustained_ticks: int


class Evidence(BaseModel):
    kind: Literal["metric", "log", "trace", "deploy", "runbook", "action"]
    ref: str
    detail: str


class RunbookMatch(BaseModel):
    runbook_id: str
    title: str
    score: float
    action: str


class Hypothesis(BaseModel):
    category: Category = "unknown"
    cause: str
    evidence_refs: list[str] = Field(default_factory=list)
    confidence: float = Field(0.5, ge=0, le=1)
    proposed_fix: str = ""
    proposed_action: Optional[Action] = None
    prevention: list[str] = Field(default_factory=list)


class Handoff(BaseModel):
    handoff_id: str = Field(default_factory=lambda: f"hof-{uuid.uuid4().hex[:8]}")
    incident_id: str
    from_agent: Agent
    to_agent: Literal["sre", "rca", "human"]
    timestamp: float = Field(default_factory=time.time)
    severity: Literal["info", "warning", "critical"] = "warning"
    trigger: Trigger
    summary: str
    evidence: list[Evidence] = Field(default_factory=list)
    actions_taken: list[str] = Field(default_factory=list)
    runbook_matches: list[RunbookMatch] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    confidence: float = Field(0.5, ge=0, le=1)
    status: Literal["escalated", "unresolved", "needs_human"] = "escalated"
    trace_id: Optional[str] = None

    def completeness(self) -> float:
        """Fraction of the fields this handoff *should* contain that are actually filled."""
        checks = [bool(self.summary.strip()), len(self.evidence) > 0, self.trigger.value is not None,
                  bool(self.trace_id)]
        if self.from_agent in ("sre", "rca"):
            checks.append(len(self.actions_taken) > 0)
        if self.from_agent == "sre":
            checks.append(True)  # runbook_matches may legitimately be empty (a miss)
        if self.from_agent == "rca":
            checks.append(len(self.hypotheses) > 0)
            checks.append(all(h.proposed_fix for h in self.hypotheses) and len(self.hypotheses) > 0)
        return sum(checks) / len(checks)


class SummaryOut(BaseModel):
    summary: str


class RunbookChoice(BaseModel):
    selected_id: Optional[str] = None
    confidence: float = 0.5
    reasoning: str = ""


class RCAOut(BaseModel):
    hypotheses: list[Hypothesis]
    reconstruction: str = ""


class JudgeOut(BaseModel):
    score: float = Field(ge=1, le=5)
    rationale: str = ""

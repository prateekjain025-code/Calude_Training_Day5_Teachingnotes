import shutil
from pathlib import Path

import pytest

from app.config import ROOT, Settings
from app.engine import Engine
from app.llm import LLMClient


@pytest.fixture
def engine(tmp_path):
    rb = tmp_path / "runbooks"
    shutil.copytree(ROOT / "runbooks", rb)
    s = Settings(mock=True, step_delay=0.0, tick_seconds=1.0, db_path=Path(":memory:"), runbook_dir=rb)
    e = Engine(s, LLMClient(s), sync=True)
    yield e
    e.telemetry.shutdown()


def run_until_incident(e: Engine, max_ticks: int = 80) -> dict:
    """Tick the simulation (agents run inline in sync mode) until an incident opens."""
    before = set(e.incidents)
    for _ in range(max_ticks):
        opened = e.tick()
        if opened:
            return e.incidents[opened[0]]
    raise AssertionError(f"no incident opened; new={set(e.incidents) - before}")


def warm_up(e: Engine, n: int = 35) -> None:
    for _ in range(n):
        e.tick()

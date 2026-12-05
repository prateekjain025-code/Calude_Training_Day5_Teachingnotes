from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

_PLACEHOLDERS = {"", "your_key_here", "sk-or-v1-xxxxxxxx", "changeme"}


def _bool(v: str | None) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes", "on"}


def _strip_comment(v: str | None) -> str:
    # tolerate "value   # comment" in .env files
    return (v or "").split(" #")[0].strip()


def load_yaml(name: str, root: Path = ROOT) -> dict:
    with open(root / "config" / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_prompt(name: str, root: Path = ROOT) -> str:
    return (root / "config" / "prompts" / f"{name}.md").read_text(encoding="utf-8").strip()


@dataclass
class Settings:
    api_key: str = ""
    model: str = "anthropic/claude-sonnet-5.5"
    base_url: str = "https://openrouter.ai/api/v1"
    mock: bool = False
    tick_seconds: float = 1.0
    step_delay: float = 1.2
    otlp_endpoint: str = ""
    price_in_per_m: float = 3.0
    price_out_per_m: float = 15.0
    db_path: Path = field(default_factory=lambda: ROOT / "data" / "aiops.db")
    runbook_dir: Path = field(default_factory=lambda: ROOT / "runbooks")
    root: Path = ROOT
    seed: int = 7

    @property
    def has_key(self) -> bool:
        return self.api_key not in _PLACEHOLDERS

    @classmethod
    def from_env(cls) -> "Settings":
        g = lambda k, d="": _strip_comment(os.getenv(k, d))  # noqa: E731
        return cls(
            api_key=g("OPENROUTER_API_KEY"),
            model=g("OPENROUTER_MODEL", "anthropic/claude-sonnet-5.5") or "anthropic/claude-sonnet-5.5",
            base_url=g("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
            mock=_bool(os.getenv("LLM_MOCK")),
            tick_seconds=float(g("TICK_SECONDS", "1.0")),
            step_delay=float(g("STEP_DELAY", "1.2")),
            otlp_endpoint=g("OTEL_EXPORTER_OTLP_ENDPOINT"),
            price_in_per_m=float(g("PRICE_IN_PER_M", "3.0")),
            price_out_per_m=float(g("PRICE_OUT_PER_M", "15.0")),
        )

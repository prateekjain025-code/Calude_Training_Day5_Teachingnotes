"""Runbook store: markdown files with YAML frontmatter. Humans can add entries at runtime."""
from __future__ import annotations

import re
import threading
from pathlib import Path

import yaml

FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)
VALID_ACTIONS = {"restart", "rollback", "clear_disk", "increase_pool"}


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "entry"


class RunbookManager:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def _parse(self, path: Path) -> dict | None:
        m = FRONT.match(path.read_text(encoding="utf-8"))
        if not m:
            return None
        meta = yaml.safe_load(m.group(1)) or {}
        meta.setdefault("id", path.stem)
        meta.setdefault("source", "seed")
        meta["body"] = m.group(2).strip()
        meta["tags"] = list(meta.get("tags") or [])
        return meta

    def list(self) -> list[dict]:
        with self.lock:
            return [e for p in sorted(self.dir.glob("*.md")) if (e := self._parse(p))]

    def get(self, rb_id: str) -> dict | None:
        return next((e for e in self.list() if e["id"] == rb_id), None)

    def add(self, entry: dict, source: str = "human") -> dict:
        action = entry.get("action")
        if action not in VALID_ACTIONS:
            raise ValueError(f"action must be one of {sorted(VALID_ACTIONS)}")
        for req in ("title", "service", "metric"):
            if not str(entry.get(req, "")).strip():
                raise ValueError(f"'{req}' is required")
        rb_id = entry.get("id") or f"rb-{_slug(entry['title'])}"
        meta = {"id": rb_id, "title": entry["title"], "service": entry["service"], "metric": entry["metric"],
                "action": action, "tags": list(entry.get("tags") or []), "source": source}
        text = "---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\n" + str(entry.get("body", "")).strip() + "\n"
        with self.lock:
            (self.dir / f"{_slug(rb_id)}.md").write_text(text, encoding="utf-8")
        return self.get(rb_id) or meta

    def remove_human_entries(self) -> int:
        n = 0
        with self.lock:
            for p in self.dir.glob("*.md"):
                e = self._parse(p)
                if e and e.get("source") == "human":
                    p.unlink(); n += 1
        return n

    def match_candidates(self, service: str, metric: str) -> list[dict]:
        return [e for e in self.list() if e["service"] in (service, "*") and e["metric"] == metric]

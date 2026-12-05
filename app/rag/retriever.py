"""RAG retriever over runbook entries, past incident reports and resolved incidents.

Default index is TF-IDF (scikit-learn): zero downloads, deterministic, works offline.
The `Retriever.search` interface is the only contract, so a dense/Chroma index can replace it.
"""
from __future__ import annotations

import threading
from pathlib import Path

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from .runbook import RunbookManager


class Retriever:
    def __init__(self, runbook: RunbookManager, incidents_dir: Path | None = None):
        self.runbook = runbook
        self.incidents_dir = incidents_dir
        self.dynamic: dict[str, dict] = {}  # resolved incidents indexed at runtime
        self.docs: list[dict] = []
        self.lock = threading.Lock()
        self.vec = None
        self.matrix = None
        self.reindex()

    def _collect(self) -> list[dict]:
        docs = []
        for e in self.runbook.list():
            docs.append({"id": f"runbook:{e['id']}", "kind": "runbook", "title": e["title"],
                         "text": f"{e['title']}. service {e['service']} metric {e['metric']} "
                                 f"action {e['action']}. {' '.join(e['tags'])}. {e['body']}",
                         "meta": {"runbook_id": e["id"], "service": e["service"], "metric": e["metric"],
                                  "action": e["action"]}})
        if self.incidents_dir and Path(self.incidents_dir).exists():
            for p in sorted(Path(self.incidents_dir).glob("*.md")):
                txt = p.read_text(encoding="utf-8")
                docs.append({"id": f"incident:{p.stem}", "kind": "incident", "title": txt.splitlines()[0].lstrip("# "),
                             "text": txt, "meta": {}})
        docs.extend(self.dynamic.values())
        return docs

    def reindex(self) -> int:
        with self.lock:
            self.docs = self._collect()
            if self.docs:
                self.vec = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, stop_words="english")
                self.matrix = self.vec.fit_transform([d["text"] for d in self.docs])
            else:
                self.vec = self.matrix = None
            return len(self.docs)

    def add_incident_doc(self, incident_id: str, title: str, text: str) -> None:
        self.dynamic[f"resolved:{incident_id}"] = {
            "id": f"resolved:{incident_id}", "kind": "resolved", "title": title, "text": text, "meta": {}}
        self.reindex()

    def clear_dynamic(self) -> None:
        self.dynamic.clear()
        self.reindex()

    def search(self, query: str, k: int = 4, kind: str | None = None) -> list[dict]:
        with self.lock:
            if self.vec is None:
                return []
            scores = cosine_similarity(self.vec.transform([query]), self.matrix)[0]
            order = scores.argsort()[::-1]
            out = []
            for i in order:
                d = self.docs[i]
                if kind and d["kind"] != kind:
                    continue
                if scores[i] <= 0:
                    break
                out.append({"source": d["id"], "kind": d["kind"], "title": d["title"], "score": round(float(scores[i]), 4),
                            "text": d["text"], "meta": d["meta"]})
                if len(out) >= k:
                    break
            return out

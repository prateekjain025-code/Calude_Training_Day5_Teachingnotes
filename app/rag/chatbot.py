"""RAG chatbot: retrieve runbook / incident passages, answer with Sonnet 5.5 and cite sources."""
from __future__ import annotations

import re
import time
import uuid

from ..config import load_prompt

_WORD = re.compile(r"[a-z0-9_]{4,}")


def _tokens(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


class Chatbot:
    def __init__(self, engine):
        self.e = engine

    def answer(self, question: str, k: int = 4) -> dict:
        e = self.e
        hits = e.retriever.search(question, k=k)
        if not hits:
            return self._log(question, "I couldn't find anything relevant in the runbook or incident history.", [], 1.0, False)
        context = "\n\n".join(f"[{h['source']}] {h['title']}\n{h['text'][:900]}" for h in hits)
        if e.llm.mock:
            top = hits[0]
            sents = re.split(r"(?<=[.!?])\s+", top["text"].strip())
            text = f"{' '.join(sents[:3])} [{top['source']}]"
        else:
            try:
                text, meta = e.llm.chat(load_prompt("chat"), f"Context:\n{context}\n\nQuestion: {question}",
                                        agent="chatbot", max_tokens=600)
            except Exception as ex:  # surface a clean message, never a stack trace or key
                return self._log(question, f"The language model is unavailable right now ({type(ex).__name__}).", hits, 0.0, False)
        return self._log(question, text.strip(), hits, self._groundedness(text, hits), self._cited(text, hits))

    @staticmethod
    def _cited(text: str, hits: list[dict]) -> bool:
        return any(f"[{h['source']}]" in text for h in hits)

    @staticmethod
    def _groundedness(text: str, hits: list[dict]) -> float:
        """Share of the answer's content words that appear in the retrieved context (cheap lexical proxy)."""
        ans = _tokens(re.sub(r"\[[^\]]+\]", "", text))
        ctx = set().union(*(_tokens(h["text"]) for h in hits)) if hits else set()
        return round(len(ans & ctx) / len(ans), 3) if ans else 0.0

    def _log(self, q: str, answer: str, hits: list[dict], grounded: float, cited: bool) -> dict:
        rec = {"id": f"chat-{uuid.uuid4().hex[:8]}", "ts": time.time(), "question": q, "answer": answer,
               "sources": [{"source": h["source"], "title": h["title"], "score": h["score"]} for h in hits],
               "groundedness": grounded, "cited": cited, "mode": self.e.llm.mode}
        self.e.db.put("chat_log", rec["id"], rec)
        return rec

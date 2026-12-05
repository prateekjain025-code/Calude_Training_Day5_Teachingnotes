"""OpenRouter client (Sonnet 5.5) with retries, schema-validated JSON and a mock mode."""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Callable, Type

import httpx
from pydantic import BaseModel, ValidationError

from .config import Settings


class LLMConfigError(RuntimeError):
    pass


class LLMError(RuntimeError):
    pass


class _Retry(Exception):
    pass


def _extract_json(text: str) -> dict:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object found in model output")
    return json.loads(text[start : end + 1])


class LLMClient:
    def __init__(self, settings: Settings):
        self.s = settings
        self.lock = threading.Lock()
        self.calls: list[dict] = []  # one record per LLM interaction, for KPIs
        if settings.mock:
            self.mode = "mock"
        elif settings.has_key:
            self.mode = "openrouter"
        else:
            raise LLMConfigError(
                "OPENROUTER_API_KEY is missing. Add it to .env (see .env.example), "
                "or set LLM_MOCK=1 to run the offline demo mode."
            )

    @property
    def mock(self) -> bool:
        return self.mode == "mock"

    def _redact(self, text: str) -> str:
        return text.replace(self.s.api_key, "***") if self.s.api_key else text

    def _post(self, messages: list[dict], max_tokens: int, temperature: float) -> dict:
        headers = {
            "Authorization": f"Bearer {self.s.api_key}",
            "Content-Type": "application/json",
            "X-Title": "AIOps Agents Demo",
        }
        body = {
            "model": self.s.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        last = "unknown error"
        for attempt in range(4):
            try:
                r = httpx.post(f"{self.s.base_url}/chat/completions", json=body, headers=headers, timeout=60)
                if r.status_code in (429, 500, 502, 503, 504):
                    raise _Retry(f"HTTP {r.status_code}")
                r.raise_for_status()
                return r.json()
            except (httpx.TimeoutException, httpx.TransportError, _Retry) as e:
                last = self._redact(str(e))
                time.sleep(min(8, 2**attempt))
            except httpx.HTTPStatusError as e:
                raise LLMError(self._redact(f"OpenRouter error {e.response.status_code}: {e.response.text[:300]}"))
        raise LLMError(f"OpenRouter unavailable after retries: {last}")

    def _record(self, agent: str, latency_ms: float, pt: int, ct: int, fallback: bool = False) -> dict:
        cost = pt / 1e6 * self.s.price_in_per_m + ct / 1e6 * self.s.price_out_per_m
        rec = {
            "agent": agent, "ts": time.time(), "latency_ms": latency_ms, "prompt_tokens": pt,
            "completion_tokens": ct, "cost": cost, "mode": self.mode, "fallback": fallback,
        }
        with self.lock:
            self.calls.append(rec)
        return rec

    def chat(self, system: str, user: str, *, agent: str = "system", max_tokens: int = 1200,
             temperature: float = 0.2) -> tuple[str, dict]:
        if self.mock:
            raise LLMError("chat() is not available in mock mode")
        t0 = time.time()
        data = self._post(
            [{"role": "system", "content": system}, {"role": "user", "content": user}], max_tokens, temperature
        )
        text = data["choices"][0]["message"]["content"] or ""
        usage = data.get("usage") or {}
        pt = int(usage.get("prompt_tokens") or (len(system) + len(user)) // 4)
        ct = int(usage.get("completion_tokens") or len(text) // 4)
        return text, self._record(agent, (time.time() - t0) * 1000, pt, ct)

    def json(self, system: str, user: str, model_cls: Type[BaseModel], *, agent: str,
             fallback: Callable[[], BaseModel], max_tokens: int = 1500) -> tuple[BaseModel, dict]:
        """Schema-validated JSON completion. Retries on bad output, then uses the heuristic fallback."""
        if self.mock:
            t0 = time.time()
            out = fallback()
            return out, self._record(agent, (time.time() - t0) * 1000, (len(system) + len(user)) // 4, 0)
        prompt = user
        for _ in range(3):
            try:
                text, meta = self.chat(system, prompt, agent=agent, max_tokens=max_tokens)
                return model_cls.model_validate(_extract_json(text)), meta
            except (ValueError, ValidationError) as e:
                prompt = f"{user}\n\nYour previous reply was invalid ({str(e)[:200]}). Reply with ONLY valid JSON."
            except LLMError:
                break
        out = fallback()
        return out, self._record(agent, 0.0, 0, 0, fallback=True)

    # ---- aggregates used by KPIs
    def usage(self, agent: str | None = None) -> dict:
        with self.lock:
            rows = [c for c in self.calls if agent is None or c["agent"] == agent]
        return {
            "calls": len(rows),
            "prompt_tokens": sum(c["prompt_tokens"] for c in rows),
            "completion_tokens": sum(c["completion_tokens"] for c in rows),
            "cost": sum(c["cost"] for c in rows),
            "errors": sum(1 for c in rows if c["fallback"]),
        }

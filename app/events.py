"""Thread-safe event bus feeding the live agent view over WebSocket."""
from __future__ import annotations

import asyncio
import threading
import time
from collections import deque


class EventBus:
    def __init__(self, maxlen: int = 1500):
        self.events: deque[dict] = deque(maxlen=maxlen)
        self.seq = 0
        self.lock = threading.Lock()
        self.subs: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []

    def publish(self, type: str, **data) -> dict:
        with self.lock:
            self.seq += 1
            ev = {"seq": self.seq, "ts": time.time(), "type": type, **data}
            if type != "metrics":  # metric ticks are streamed but not replayed
                self.events.append(ev)
            subs = list(self.subs)
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(self._put, q, ev)
            except RuntimeError:  # loop closed
                pass
        return ev

    @staticmethod
    def _put(q: asyncio.Queue, ev: dict) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        q.put_nowait(ev)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        with self.lock:
            self.subs.append((asyncio.get_running_loop(), q))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self.lock:
            self.subs = [(l, x) for l, x in self.subs if x is not q]

    def recent(self, n: int = 300) -> list[dict]:
        with self.lock:
            return list(self.events)[-n:]

    def clear(self) -> None:
        with self.lock:
            self.events.clear()

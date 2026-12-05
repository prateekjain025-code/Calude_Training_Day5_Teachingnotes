"""Synthetic microservice world: topology, fault injection, simulated remediation.

Nothing here touches real infrastructure; "actions" only mutate this in-memory simulation.
"""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field

SERVICES = ["gateway", "orders", "payments", "inventory", "db"]
CALLS = {
    "gateway": ["orders"],
    "orders": ["payments", "inventory"],
    "payments": ["db"],
    "inventory": ["db"],
    "db": [],
}
BASE = {
    "gateway": dict(latency_p99=180, rps=220),
    "orders": dict(latency_p99=140, rps=140),
    "payments": dict(latency_p99=120, rps=90),
    "inventory": dict(latency_p99=90, rps=110),
    "db": dict(latency_p99=40, rps=300),
}
BASE_COMMON = dict(error_rate=0.3, cpu_pct=35.0, memory_pct=45.0, disk_pct=40.0)

# which simulated action cures which fault kind
CURES = {
    "restart": "memory_leak",
    "clear_disk": "disk_full",
    "increase_pool": "db_pool",
    "rollback": "bad_deploy",
}
ACTIONS = list(CURES)


def downstream(service: str) -> set[str]:
    out: set[str] = set()
    stack = list(CALLS.get(service, []))
    while stack:
        s = stack.pop()
        if s not in out:
            out.add(s)
            stack.extend(CALLS.get(s, []))
    return out


@dataclass
class Fault:
    id: str
    kind: str
    service: str
    start_tick: int
    start_ts: float
    duration: int | None = None
    fixed_at: int | None = None
    fixed_by: str | None = None
    scenario: str | None = None
    version: str | None = None


@dataclass
class StepOutput:
    ts: float
    logs: list[tuple[str, str, str]] = field(default_factory=list)
    requests: list[dict] = field(default_factory=list)


class World:
    def __init__(self, seed: int = 7, now: float | None = None):
        self.rng = random.Random(seed)
        self.tick = 0
        self.faults: list[Fault] = []
        self.history: list[Fault] = []
        self.lock = threading.RLock()
        now = now or time.time()
        # a decoy, old deploy so RCA has to pick the *relevant* change
        self.events: list[dict] = [{"ts": now - 86400, "kind": "deploy", "service": "orders",
                                     "version": "v1.8.0", "ref": "deploy:orders@v1.8.0"}]
        self.state: dict[str, dict[str, float]] = {s: self._baseline(s) for s in SERVICES}
        self._n = 0

    @staticmethod
    def _baseline(svc: str) -> dict[str, float]:
        return {**BASE_COMMON, **BASE[svc]}

    # ---- fault management
    def inject(self, kind: str, service: str, duration: int | None = None, scenario: str | None = None,
               now: float | None = None) -> Fault:
        with self.lock:
            now = now or time.time()
            self._n += 1
            f = Fault(f"fault-{self._n}", kind, service, self.tick, now, duration, scenario=scenario)
            if kind == "bad_deploy":
                f.version = f"v2.3.{self._n}"
                self.events.append({"ts": now - 20, "kind": "deploy", "service": service, "version": f.version,
                                    "ref": f"deploy:{service}@{f.version}"})
            self.faults.append(f)
            return f

    def apply_action(self, service: str, action: str) -> dict:
        """Simulated remediation. Returns what (if anything) it fixed."""
        with self.lock:
            if action not in CURES:
                return {"applied": False, "fixed": [], "detail": f"unknown action '{action}'"}
            kind = CURES[action]
            fixed = []
            for f in self.faults:
                if f.service == service and f.kind == kind and f.fixed_at is None:
                    f.fixed_at = self.tick
                    f.fixed_by = action
                    fixed.append(f.id)
            detail = (f"{action} on {service}: cleared {kind}" if fixed
                      else f"{action} on {service}: no matching fault, no effect")
            return {"applied": True, "fixed": fixed, "detail": detail}

    def active_faults(self, service: str | None = None) -> list[Fault]:
        with self.lock:
            return [f for f in self.faults if f.fixed_at is None and (service is None or f.service == service)]

    # ---- simulation
    def _mult(self, f: Fault) -> float:
        if f.fixed_at is None:
            return 1.0
        return max(0.0, 1 - (self.tick - f.fixed_at) / 2)

    def step(self, now: float | None = None) -> StepOutput:
        with self.lock:
            self.tick += 1
            now = now or time.time()
            out = StepOutput(ts=now)
            st = {s: self._baseline(s) for s in SERVICES}
            for s in SERVICES:  # organic noise
                st[s]["latency_p99"] *= 1 + self.rng.uniform(-0.04, 0.04)
                st[s]["rps"] *= 1 + self.rng.uniform(-0.05, 0.05)
                st[s]["cpu_pct"] += self.rng.uniform(-2, 2)
                st[s]["error_rate"] += self.rng.uniform(0, 0.15)
                st[s]["memory_pct"] += self.rng.uniform(-0.5, 0.5)

            for f in list(self.faults):
                age = self.tick - f.start_tick
                m = self._mult(f)
                if f.duration is not None and age > f.duration and f.fixed_at is None:
                    f.fixed_at = self.tick  # self-heals (transient)
                    f.fixed_by = "self"
                if f.fixed_at is not None and m == 0:
                    self.faults.remove(f)
                    self.history.append(f)
                    continue
                self._apply(f, age, m, st, out)

            # latency/error cascade to callers (reverse topological order)
            for s in ["db", "inventory", "payments", "orders", "gateway"]:
                for callee in CALLS[s]:
                    dl = max(0.0, st[callee]["latency_p99"] - BASE[callee]["latency_p99"] * 1.1)
                    de = max(0.0, st[callee]["error_rate"] - 1.0)
                    st[s]["latency_p99"] += 0.3 * dl
                    st[s]["error_rate"] += 0.2 * de
            for s in SERVICES:
                for k in ("cpu_pct", "memory_pct", "disk_pct", "error_rate"):
                    st[s][k] = max(0.0, min(100.0, st[s][k]))
            self.state = st

            for s in SERVICES:  # background INFO logs
                if self.rng.random() < 0.6:
                    out.logs.append((s, "INFO", self.rng.choice([
                        "request completed status=200", "health check ok", "cache hit ratio 0.93",
                        "connection established", "batch flush ok"])))
            out.requests = [self._request() for _ in range(3)]
            return out

    def _apply(self, f: Fault, age: int, m: float, st: dict, out: StepOutput) -> None:
        s = st[f.service]
        log = out.logs.append
        if f.kind == "memory_leak":
            p = min(1.0, age / 8)
            s["memory_pct"] += 50 * p * m
            s["cpu_pct"] += 15 * p * m
            s["latency_p99"] += 150 * p * m
            s["error_rate"] += 6 * max(0.0, (p - 0.85) / 0.15) * m
            if m > 0 and p > 0.4:
                log((f.service, "WARN", f"heap usage {s['memory_pct']:.0f}%, GC pauses increasing"))
            if m > 0 and s["memory_pct"] > 88:
                log((f.service, "ERROR", "java.lang.OutOfMemoryError: Java heap space (approaching limit)"))
        elif f.kind == "db_pool":
            p = min(1.0, age / 3)
            s["latency_p99"] += 1500 * p * m
            s["error_rate"] += 8 * p * p * m
            s["cpu_pct"] += 8 * p * m
            if m > 0:
                log((f.service, "ERROR", "HikariPool-1 - Connection is not available, request timed out "
                                         "after 30000ms (connection pool exhausted)"))
        elif f.kind == "disk_full":
            p = min(1.0, age / 8)
            s["disk_pct"] += 58 * p * m
            s["error_rate"] += 5 * max(0.0, (p - 0.9) / 0.1) * m
            if m > 0 and p > 0.5:
                log((f.service, "WARN", f"disk usage {s['disk_pct']:.0f}% on /var/log"))
            if m > 0 and s["disk_pct"] > 90:
                log((f.service, "ERROR", "write failed: No space left on device (/var/log/app.log)"))
        elif f.kind == "bad_deploy":
            p = min(1.0, age / 2)
            s["latency_p99"] += 2000 * p * m
            s["error_rate"] += 12 * p * p * m
            s["cpu_pct"] += 12 * p * m
            if m > 0:
                log((f.service, "ERROR", f"HTTP 500 NullPointerException in ChargeHandler.parse "
                                         f"(payload schema mismatch) release {f.version}"))
        elif f.kind == "transient_spike":
            s["latency_p99"] += 1800 * m
            if m > 0:
                log((f.service, "WARN", "upstream connect timeout (transient network blip)"))

    def _request(self) -> dict:
        """One synthetic user request: per-service span durations (s) and error flags."""
        r = self.rng
        d, e = {}, {}
        for s in SERVICES:
            lat = self.state[s]["latency_p99"] / 1000
            d[s] = lat * r.uniform(0.25, 0.6)
            e[s] = r.random() * 100 < self.state[s]["error_rate"]
        return {"dur": d, "err": e}

    # ---- views
    def snapshot(self) -> dict:
        with self.lock:
            return {s: dict(v) for s, v in self.state.items()}

    def recent_deploys(self, now: float, window: float = 900) -> list[dict]:
        return [e for e in self.events if now - e["ts"] <= window]

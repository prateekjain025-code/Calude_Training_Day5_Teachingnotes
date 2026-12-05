"""FastAPI app: REST + WebSocket for the dashboard, agent live view, chatbot, HITL and KPIs."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import kpi
from .engine import Engine
from .llm import LLMConfigError
from .synthetic.scenarios import SCENARIOS, list_scenarios
from .synthetic.world import CALLS, SERVICES

UI = Path(__file__).resolve().parent.parent / "ui"
engine: Engine | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global engine
    try:
        engine = Engine()
    except LLMConfigError as e:
        raise SystemExit(f"\n[config error] {e}\n")
    engine.start()
    yield
    engine.stop()


app = FastAPI(title="Agentic AIOps", lifespan=lifespan)


def E() -> Engine:
    assert engine is not None
    return engine


class ChatIn(BaseModel):
    question: str


class RunbookIn(BaseModel):
    id: str | None = None
    title: str
    service: str
    metric: str
    action: str
    tags: list[str] = []
    body: str = ""


class ReviewIn(BaseModel):
    decision: str
    hypothesis_index: int = 0
    notes: str = ""
    execute: bool = True
    runbook_entry: RunbookIn | None = None


@app.get("/api/health")
def health():
    e = E()
    return {"ok": True, "mode": e.llm.mode, "model": e.s.model, "tick": e.world.tick,
            "otlp_export": e.telemetry.exporting}


@app.get("/api/state")
def state():
    e = E()
    return {"services": SERVICES, "calls": CALLS, "thresholds": e.thresholds, "tick": e.world.tick,
            "metrics": e.world.snapshot(), "agents": e.agent_state, "mode": e.llm.mode, "model": e.s.model,
            "scenarios": list_scenarios()}


@app.get("/api/metrics")
def metrics(window: int = 120):
    e = E()
    return {s: {m: [[round(t, 2), round(v, 2)] for t, v in e.store.series(s, m, window)]
                for m in e.thresholds["metrics"]} | {"rps": [[round(t, 2), round(v, 2)] for t, v in e.store.series(s, "rps", window)]}
            for s in SERVICES}


@app.get("/api/events")
def events(n: int = 300):
    return E().bus.recent(n)


@app.get("/api/incidents")
def incidents():
    return sorted(E().incidents.values(), key=lambda i: i["detected_at"], reverse=True)


@app.get("/api/incidents/{iid}")
def incident(iid: str):
    e = E()
    inc = e.incidents.get(iid)
    if not inc:
        raise HTTPException(404, "unknown incident")
    return {**inc, "handoffs": e.handoffs_for(iid)}


@app.post("/api/scenarios/{name}/inject")
def inject(name: str):
    if name not in SCENARIOS:
        raise HTTPException(404, f"unknown scenario; choose from {list(SCENARIOS)}")
    return E().inject(name)


@app.post("/api/incidents/{iid}/review")
def review(iid: str, body: ReviewIn):
    try:
        return E().review(iid, body.decision, body.hypothesis_index, body.notes, body.execute,
                          body.runbook_entry.model_dump() if body.runbook_entry else None)
    except KeyError:
        raise HTTPException(404, "unknown incident")
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.get("/api/runbook")
def runbook_list():
    return E().runbook.list()


@app.post("/api/runbook")
def runbook_add(entry: RunbookIn):
    e = E()
    try:
        rb = e.runbook.add(entry.model_dump())
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    e.retriever.reindex()
    return rb


@app.post("/api/chat")
def chat(body: ChatIn):
    if not body.question.strip():
        raise HTTPException(400, "question is empty")
    return E().chatbot.answer(body.question)


@app.get("/api/kpis")
def kpis():
    return kpi.compute(E())


@app.post("/api/reset")
def reset():
    E().reset()
    return {"ok": True}


@app.websocket("/ws")
async def ws(sock: WebSocket):
    e = E()
    await sock.accept()
    q = e.bus.subscribe()
    try:
        await sock.send_json({"type": "snapshot", "events": e.bus.recent(300), "agents": e.agent_state})
        while True:
            ev = await q.get()
            await sock.send_json(ev)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        e.bus.unsubscribe(q)


@app.get("/")
def index():
    return FileResponse(UI / "index.html")


app.mount("/static", StaticFiles(directory=UI), name="static")

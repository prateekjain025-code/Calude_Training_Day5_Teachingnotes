# Agentic AIOps: RAG chatbot + Observability / SRE / RCA agents

A demo incident-response platform. Synthetic OpenTelemetry signals drive three cooperating agents, with a human in the loop and a RAG chatbot over the runbook. Claude Sonnet 5.5 is reached through OpenRouter.

```mermaid
flowchart LR
  G[Synthetic world<br/>gateway→orders→payments→db] -->|OTel metrics + traces + logs| T[(Telemetry store)]
  T --> O[Observability agent<br/>threshold + anomaly]
  O -- handoff --> S[SRE agent<br/>runbook RAG · fix · debug]
  S -- resolved --> R((Resolved))
  S -- handoff --> C[RCA agent<br/>timeline + hypotheses]
  C -- handoff --> H[Human review]
  H -- approve + new runbook entry --> RB[(Runbook)]
  RB -. re-indexed .-> S
  RB --> Q[RAG chatbot]
```

## Run

```bash
pip install -r requirements.txt
cp .env.example .env            # put your OPENROUTER_API_KEY in .env
make run                        # live: Sonnet 5.5 via OpenRouter  → http://localhost:8000
make demo                       # offline: LLM_MOCK=1, deterministic heuristics, no key needed
make test                       # 14 tests, mock mode
```

Without a key (and without `LLM_MOCK=1`) the app refuses to start with a clear message. The key is only read from `.env`/environment and is redacted from error output. `OPENROUTER_MODEL` defaults to `anthropic/claude-sonnet-5.5`; **verify the slug on openrouter.ai/models**. Docker: `docker compose up`.

## UI tabs
| Tab | What it shows |
|---|---|
| Dashboard | Grafana-style dark panels, live over WebSocket: per-service stat tiles, 6 time-series with critical-threshold lines and hover tooltips, health heat-map, health gauge, incident table, scenario injector |
| Agent Live View | 4 swim-lanes (state per agent), streaming execution feed (steps, tool calls, RAG retrievals, LLM decisions, handoffs); click a row for its JSON payload; filter by incident |
| Chatbot | RAG over runbook, past incidents and resolved incidents, with citations and a groundedness score |
| Review & Runbook | Human queue: ranked RCA hypotheses with evidence, approve (optionally run the simulated fix) or reject, and add a known fix to the runbook, which the SRE agent can use immediately |
| KPI Evaluation | System / process / quality KPIs per agent (+ chatbot), with targets from `config/kpi_targets.yaml` |

## Agents and handoffs
Every hop is a validated `Handoff` (`app/agents/handoff.py`): `incident_id, from/to agent, severity, trigger(metric, service, value, threshold, sustained_ticks), summary, evidence[] (metric/log/trace/deploy/runbook/action refs), actions_taken, runbook_matches, hypotheses, confidence, status, trace_id`. Each is persisted to SQLite and emitted as an OTel span, so all agent steps for one incident share a trace.

* **Observability** — sustained breach (N ticks) per `config/thresholds.yaml`; when several metrics breach it reports the first to breach; suppresses latency/error cascades already explained by a downstream incident.
* **SRE** — retrieves runbook passages (RAG), gates on service + metric, LLM picks among candidates; applies the fix and verifies recovery. On a miss, debugs from logs using only whitelisted rules (`config/debug_rules.yaml`). Watches up to 8 s for self-recovery (transient) before escalating.
* **RCA** — rebuilds a timeline (deploys, metric onsets, log groups, slow spans, SRE actions), ranks up to 3 hypotheses constrained to a fixed category list, cites only evidence ids present in the bundle (invalid ids are dropped and counted as hallucinations), and scores its own report with an LLM judge.

## Scenarios (synthetic, with ground truth)
`memory_leak` and `db_pool_exhaustion` (runbook hit) · `disk_full` (miss → SRE debugs) · `bad_deploy` (miss → RCA → human) · `transient_spike` (false positive). Demo loop: inject **Payments bad deploy**, review it, approve with "add to runbook", inject it again; the SRE agent now resolves it alone.

## Telemetry / OpenTelemetry
Metrics are produced through the real OTel SDK (ObservableGauges read via an in-memory reader) and traces through a real `TracerProvider`; logs are stored in OTel LogRecord shape. Set `OTEL_EXPORTER_OTLP_ENDPOINT` to additionally export spans and metrics over OTLP/gRPC to a Collector. The synthetic generator is the only part to replace to consume a real source.

## KPIs
Computed in `app/kpi.py` from stored runs and scenario ground truth. *System*: step latency, tokens, cost, handoff success. *Process*: MTTD/MTTA/MTTR, runbook hit rate, auto-resolution, handoff completeness, HITL turnaround, runbook growth. *Quality*: detection precision/recall/FP rate, remediation success, fix-action accuracy, escalation correctness, RCA top-1/top-3 accuracy, judge score, ungrounded-evidence rate, chatbot groundedness and citation rate.

## Known limits (honest notes)
* **Retrieval is TF-IDF**, not ChromaDB/dense embeddings: no model download and deterministic. `Retriever.search` is the only interface, so a dense index can replace it.
* **Remediation is simulated**; actions only change the synthetic world.
* The live OpenRouter path is implemented (retries, schema-validated JSON, fallbacks) but is only exercised end-to-end with a real key; automated tests and the offline demo use mock mode.
* Token cost uses `PRICE_IN_PER_M` / `PRICE_OUT_PER_M`; set them to your OpenRouter pricing.
* While an incident awaits human review, further latency/error incidents on its callers stay suppressed (resource faults are still reported).

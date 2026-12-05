"use strict";
/* AIOps Agent Control UI: Grafana-style live dashboard, agent live view, chatbot, HITL review, KPIs. */
const $ = (s, r = document) => r.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) { let m = r.statusText; try { m = (await r.json()).detail || m; } catch {} throw new Error(m); }
  return r.json();
}
const post = (p, body) => api(p, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body ?? {}) });

const PANELS = [
  { m: "latency_p99", title: "Latency p99", unit: "ms" }, { m: "error_rate", title: "Error rate", unit: "%" },
  { m: "cpu_pct", title: "CPU", unit: "%" }, { m: "memory_pct", title: "Memory", unit: "%" },
  { m: "disk_pct", title: "Disk", unit: "%" }, { m: "rps", title: "Throughput", unit: "req/s" },
];
const SERIES = ["--s1", "--s2", "--s3", "--s4", "--s5"]; // fixed order, one colour per service
const AGENT_META = {
  observability: { label: "Observability", role: "Detects threshold breaches from OTel signals", c: "--s1" },
  sre: { label: "SRE", role: "Runbook lookup, remediation, debugging", c: "--s3" },
  rca: { label: "RCA", role: "Reconstructs incident, ranks hypotheses", c: "--s5" },
  human: { label: "Human", role: "Reviews RCA, updates the runbook", c: "--s4" },
  system: { label: "System", role: "", c: "--line" },
};
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const S = { services: [], thr: {}, series: {}, incidents: [], events: [], agents: {}, tick: 0, scenarios: [], filter: "", selEvent: null, selInc: null, hover: null };

/* ------------------------------------------------------------------ tabs */
document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach((x) => x.classList.toggle("active", x === b));
  document.querySelectorAll(".tabpane").forEach((p) => p.classList.toggle("active", p.id === "tab-" + b.dataset.tab));
  onTab(b.dataset.tab);
}));
const activeTab = () => document.querySelector(".tab.active").dataset.tab;
function onTab(t) {
  if (t === "dash") scheduleDraw();
  if (t === "kpi") loadKpis();
  if (t === "review") { loadRunbook(); renderReviewList(); }
  if (t === "agents") renderFeed(true);
}

/* ------------------------------------------------------------------ boot */
async function boot() {
  const st = await api("/api/state");
  Object.assign(S, { services: st.services, thr: st.thresholds, agents: st.agents, tick: st.tick, scenarios: st.scenarios });
  $("#mode-pill").textContent = st.mode === "mock" ? "MOCK LLM (offline)" : "LIVE · " + st.model;
  S.services.forEach((s) => (S.series[s] = {}));
  const m = await api("/api/metrics?window=300");
  for (const s of S.services) for (const k in m[s]) S.series[s][k] = m[s][k];
  S.events = (await api("/api/events?n=400")).filter((e) => e.type !== "metrics");
  buildDashboard(); buildLanes(); buildScenarioButtons(); buildNewRb();
  await refreshIncidents();
  renderAll(); connect();
  setInterval(() => { if (activeTab() === "kpi") loadKpis(); }, 4000);
  setInterval(refreshIncidents, 3000);
}

function connect() {
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  ws.onopen = () => { $("#conn").className = "led on"; $("#conn-t").textContent = "live"; };
  ws.onclose = () => { $("#conn").className = "led off"; $("#conn-t").textContent = "offline"; setTimeout(connect, 2000); };
  ws.onmessage = (m) => onEvent(JSON.parse(m.data));
}

let incTimer = null;
function onEvent(ev) {
  if (ev.type === "snapshot") { S.agents = ev.agents; renderLanes(); return; }
  if (ev.type === "metrics") {
    S.tick = ev.tick; $("#tick").textContent = "tick " + ev.tick;
    for (const s in ev.data) for (const k in ev.data[s]) { const a = (S.series[s][k] ||= []); a.push([ev.ts, ev.data[s][k]]); if (a.length > 600) a.shift(); }
    scheduleDraw(); return;
  }
  if (ev.type === "reset") { S.events = []; S.incidents = []; S.services.forEach((s) => (S.series[s] = {})); renderAll(); return; }
  if (ev.type === "agent_state") { S.agents[ev.agent] = { state: ev.state, incident: ev.incident_id }; renderLanes(); return; }
  S.events.push(ev); if (S.events.length > 800) S.events.shift();
  if (AGENT_META[ev.agent]) lastMsg[ev.agent] = ev.message;
  renderLanes(); appendFeed(ev); renderMiniFeed();
  if (["incident", "handoff", "resolved", "human_needed", "human"].includes(ev.type)) {
    clearTimeout(incTimer); incTimer = setTimeout(refreshIncidents, 150);
  }
}
const lastMsg = {};

async function refreshIncidents() {
  S.incidents = await api("/api/incidents");
  renderIncidents(); fillIncFilter(); renderReviewList();
  const n = S.incidents.filter((i) => i.status === "awaiting_human").length;
  const b = $("#review-badge"); b.hidden = !n; b.textContent = n;
}
function renderAll() { renderStats(); renderHeat(); renderGauge(); renderIncidents(); renderLanes(); renderFeed(true); renderMiniFeed(); scheduleDraw(); }

/* ------------------------------------------------------------------ dashboard */
function buildDashboard() {
  $("#chart-grid").innerHTML = PANELS.map((p) => `
    <div class="panel"><h3>${p.title} <span class="muted">(${p.unit})</span></h3>
      <div class="chart-wrap"><canvas class="chart" id="c-${p.m}"></canvas></div>
      <div class="legend">${S.services.map((s, i) => `<span><i style="background:var(${SERIES[i]})"></i>${s}</span>`).join("")}
      ${S.thr.metrics[p.m] ? `<span><i style="background:var(--critical)"></i>critical ${S.thr.metrics[p.m].crit}${p.unit === "ms" ? " ms" : "%"}</span>` : ""}</div></div>`).join("");
  PANELS.forEach((p) => {
    const c = $("#c-" + p.m);
    c.addEventListener("mousemove", (e) => { S.hover = { m: p.m, x: e.offsetX, cx: e.clientX, cy: e.clientY }; scheduleDraw(); });
    c.addEventListener("mouseleave", () => { S.hover = null; $("#tooltip").hidden = true; scheduleDraw(); });
  });
  $("#window").addEventListener("change", scheduleDraw);
  $("#reset-btn").addEventListener("click", async () => { if (confirm("Reset incidents, telemetry and human-added runbook entries?")) { await post("/api/reset"); location.reload(); } });
}
function buildScenarioButtons() {
  $("#scenario-btns").innerHTML = S.scenarios.map((s) => `<button class="btn sc" data-sc="${s.name}" title="${esc(s.description)}">${esc(s.title)}</button>`).join("");
  document.querySelectorAll("[data-sc]").forEach((b) => b.addEventListener("click", async () => { b.disabled = true; try { await post(`/api/scenarios/${b.dataset.sc}/inject`); } finally { setTimeout(() => (b.disabled = false), 800); } }));
}

let drawQueued = false;
function scheduleDraw() { if (drawQueued) return; drawQueued = true; requestAnimationFrame(() => { drawQueued = false; draw(); }); }
function draw() {
  if (activeTab() !== "dash") return;
  const n = +$("#window").value;
  PANELS.forEach((p) => drawChart(p, n));
  renderStats(); renderHeat(); renderGauge();
}
function fmt(v, m) { return v == null ? "–" : (m === "latency_p99" || m === "rps" ? v.toFixed(0) : v.toFixed(1)); }
function drawChart(p, n) {
  const cv = $("#c-" + p.m); if (!cv) return;
  const dpr = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight;
  cv.width = W * dpr; cv.height = H * dpr;
  const ctx = cv.getContext("2d"); ctx.scale(dpr, dpr);
  const L = 40, R = 8, T = 8, B = 18, pw = W - L - R, ph = H - T - B;
  const data = S.services.map((s) => (S.series[s][p.m] || []).slice(-n));
  const len = Math.max(1, ...data.map((d) => d.length));
  const crit = S.thr.metrics[p.m]?.crit;
  let ymax = Math.max(1, ...data.flat().map((d) => d[1]), crit ? crit * 1.05 : 0) * 1.08;
  if (p.unit === "%") ymax = Math.min(Math.max(ymax, 10), 105);
  const X = (i, l) => L + (pw * (i + (len - l))) / Math.max(1, len - 1), Y = (v) => T + ph - (ph * v) / ymax;
  ctx.font = "10px Inter, sans-serif"; ctx.fillStyle = css("--text-secondary"); ctx.strokeStyle = css("--grid"); ctx.lineWidth = 1;
  for (let g = 0; g <= 4; g++) { const v = (ymax * g) / 4, y = Y(v); ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(W - R, y); ctx.stroke(); ctx.textAlign = "right"; ctx.fillText(fmt(v, p.m), L - 5, y + 3); }
  ctx.textAlign = "left"; ctx.fillText(`-${len}s`, L, H - 4); ctx.textAlign = "right"; ctx.fillText("now", W - R, H - 4);
  if (crit) { ctx.strokeStyle = css("--critical"); ctx.setLineDash([5, 4]); ctx.beginPath(); ctx.moveTo(L, Y(crit)); ctx.lineTo(W - R, Y(crit)); ctx.stroke(); ctx.setLineDash([]); }
  data.forEach((d, si) => {
    if (!d.length) return;
    ctx.strokeStyle = css(SERIES[si]); ctx.lineWidth = 2; ctx.lineJoin = "round"; ctx.beginPath();
    d.forEach((pt, i) => { const x = X(i, d.length), y = Y(pt[1]); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); }); ctx.stroke();
  });
  const h = S.hover;
  if (h && h.m === p.m) {
    const i = Math.round(((h.x - L) / pw) * (len - 1)), idx = Math.min(len - 1, Math.max(0, i));
    const x = L + (pw * idx) / Math.max(1, len - 1);
    ctx.strokeStyle = css("--text-secondary"); ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(x, T); ctx.lineTo(x, T + ph); ctx.stroke();
    let rows = "", ts = null;
    data.forEach((d, si) => {
      const pt = d[d.length - len + idx]; if (!pt) return; ts = pt[0];
      ctx.fillStyle = css(SERIES[si]); ctx.strokeStyle = css("--surface-1"); ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(x, Y(pt[1]), 4, 0, 7); ctx.fill(); ctx.stroke();
      rows += `<div><i style="background:var(${SERIES[si]})"></i>${S.services[si]}: <b style="display:inline">${fmt(pt[1], p.m)} ${p.unit}</b></div>`;
    });
    const tt = $("#tooltip"); tt.hidden = false;
    tt.innerHTML = `<b>${ts ? new Date(ts * 1000).toLocaleTimeString() : ""}</b>${rows}`;
    tt.style.left = Math.min(h.cx + 14, innerWidth - 220) + "px"; tt.style.top = h.cy + 14 + "px";
  }
}
function svcStatus(s) {
  let st = "ok";
  for (const [m, c] of Object.entries(S.thr.metrics)) { const v = (S.series[s][m] || []).at(-1)?.[1]; if (v == null) continue; if (v >= c.crit) return "bad"; if (v >= c.warn) st = "warn"; }
  return st;
}
const ICON = { ok: "✓", warn: "▲", bad: "✕", na: "–" }, LABEL = { ok: "healthy", warn: "degraded", bad: "critical", na: "n/a" };
function renderStats() {
  const last = (s, m) => (S.series[s]?.[m] || []).at(-1)?.[1];
  $("#stat-row").innerHTML = S.services.map((s) => {
    const st = svcStatus(s);
    return `<div class="stat ${st}"><div class="nm"><span>${s}</span><span class="st ${st}">${ICON[st]} ${LABEL[st]}</span></div>
      <div class="big">${fmt(last(s, "latency_p99"), "latency_p99")}<span class="muted" style="font-size:12px"> ms p99</span></div>
      <div class="sub">err ${fmt(last(s, "error_rate"), "e")}% · cpu ${fmt(last(s, "cpu_pct"), "c")}% · mem ${fmt(last(s, "memory_pct"), "m")}%</div></div>`;
  }).join("");
}
function cellStatus(m, v) { const c = S.thr.metrics[m]; return v == null ? "na" : v >= c.crit ? "bad" : v >= c.warn ? "warn" : "ok"; }
function renderHeat() {
  const ms = Object.keys(S.thr.metrics);
  $("#heatmap").innerHTML = `<table class="heat"><tr><th></th>${ms.map((m) => `<th>${m.replace("_pct", "").replace("_p99", "").replace("_", " ")}</th>`).join("")}</tr>` +
    S.services.map((s) => `<tr><td class="rl">${s}</td>${ms.map((m) => { const v = (S.series[s][m] || []).at(-1)?.[1], st = cellStatus(m, v); return `<td class="${st}">${st === "ok" || st === "na" ? "" : ICON[st] + " "}${fmt(v, m)}</td>`; }).join("")}</tr>`).join("") + "</table>";
}
function renderGauge() {
  const cv = $("#gauge"), ctx = cv.getContext("2d"), dpr = window.devicePixelRatio || 1;
  cv.width = 260 * dpr; cv.height = 170 * dpr; ctx.scale(dpr, dpr);
  let ok = 0, tot = 0; for (const s of S.services) for (const m in S.thr.metrics) { const v = (S.series[s][m] || []).at(-1)?.[1]; if (v == null) continue; tot++; if (v < S.thr.metrics[m].warn) ok++; }
  const pct = tot ? ok / tot : 1, cx = 130, cy = 120, r = 82;
  ctx.lineWidth = 16; ctx.lineCap = "butt"; ctx.strokeStyle = css("--surface-2"); ctx.beginPath(); ctx.arc(cx, cy, r, Math.PI, 2 * Math.PI); ctx.stroke();
  const col = pct >= 0.9 ? css("--good") : pct >= 0.7 ? css("--warning") : css("--critical");
  ctx.strokeStyle = col; ctx.beginPath(); ctx.arc(cx, cy, r, Math.PI, Math.PI + Math.PI * pct); ctx.stroke();
  ctx.fillStyle = css("--text-primary"); ctx.font = "600 30px Inter, sans-serif"; ctx.textAlign = "center"; ctx.fillText(Math.round(pct * 100) + "%", cx, cy - 4);
  ctx.fillStyle = col; ctx.font = "12px Inter, sans-serif"; ctx.fillText(pct >= 0.9 ? "✓ healthy" : pct >= 0.7 ? "▲ degraded" : "✕ critical", cx, cy + 16);
  $("#gauge-sub").textContent = `${ok}/${tot} signals within warn thresholds`;
}
function renderIncidents() {
  const rows = S.incidents.slice(0, 8);
  $("#incident-table").innerHTML = rows.length ? `<table><tr><th>ID</th><th>Service · metric</th><th>Status</th><th>Resolved by</th></tr>` +
    rows.map((i) => `<tr class="click" data-inc="${i.id}"><td>${i.id}</td><td>${i.service} · ${i.metric}</td><td><span class="tag ${i.status}">${i.status.replace("_", " ")}</span></td><td>${esc(i.resolved_by || "–")}</td></tr>`).join("") + "</table>" : `<span class="muted">No incidents yet. Inject a scenario above.</span>`;
  document.querySelectorAll("[data-inc]").forEach((r) => r.addEventListener("click", () => { S.filter = r.dataset.inc; $("#inc-filter").value = S.filter; document.querySelector('[data-tab="agents"]').click(); }));
}
function renderMiniFeed() {
  const evs = S.events.filter((e) => ["step", "handoff", "resolved", "incident", "human_needed", "scenario"].includes(e.type)).slice(-12).reverse();
  $("#mini-feed").innerHTML = evs.map((e) => rowHtml(e)).join("");
}

/* ------------------------------------------------------------------ agent live view */
function buildLanes() {
  $("#lanes").innerHTML = Object.entries(AGENT_META).filter(([k]) => k !== "system").map(([k, a]) =>
    `<div class="lane" id="lane-${k}" style="--c:var(${a.c})"><h4>${a.label}</h4><div class="role">${a.role}</div><span class="state"></span><span class="muted inc"></span><div class="last"></div></div>`).join("");
  $("#inc-filter").addEventListener("change", (e) => { S.filter = e.target.value; renderFeed(true); });
}
function renderLanes() {
  for (const k of ["observability", "sre", "rca", "human"]) {
    const l = $("#lane-" + k); if (!l) continue;
    const a = S.agents[k] || { state: "idle" };
    l.className = "lane " + a.state;
    $(".state", l).textContent = (a.state === "working" ? "● working" : a.state === "waiting" ? "▲ awaiting review" : "○ idle");
    $(".inc", l).textContent = a.incident ? " " + a.incident : "";
    $(".last", l).textContent = lastMsg[k] || "";
  }
}
function fillIncFilter() {
  const sel = $("#inc-filter"), cur = sel.value;
  sel.innerHTML = `<option value="">All incidents</option>` + S.incidents.map((i) => `<option value="${i.id}">${i.id} · ${i.service} ${i.metric}</option>`).join("");
  sel.value = cur;
}
const TYPE_ICON = { step: "▸", tool_call: "⚙", rag: "⌕", llm: "✦", handoff: "➜", incident: "◆", resolved: "✓", human: "☺", human_needed: "▲", scenario: "⚡", reset: "↺" };
function rowHtml(e, sel) {
  const a = AGENT_META[e.agent] || AGENT_META.system;
  const t = new Date(e.ts * 1000).toLocaleTimeString([], { hour12: false });
  return `<div class="row${sel ? " sel" : ""}" data-seq="${e.seq}" style="--c:var(${a.c})"><span class="t">${t}</span><span class="who">${a.label}</span><span><span class="k">${TYPE_ICON[e.type] || "•"}</span> ${esc(e.message)}${e.incident_id ? ` <span class="muted">${e.incident_id}</span>` : ""}</span></div>`;
}
const feedEvents = () => S.events.filter((e) => e.type !== "agent_state" && (!S.filter || e.incident_id === S.filter || e.type === "scenario"));
function renderFeed() {
  const f = $("#feed"); f.innerHTML = feedEvents().map((e) => rowHtml(e, e.seq === S.selEvent)).join(""); bindRows(f); if ($("#autoscroll").checked) f.scrollTop = f.scrollHeight;
}
function appendFeed(ev) {
  if (ev.type === "agent_state" || (S.filter && ev.incident_id !== S.filter && ev.type !== "scenario")) return;
  const f = $("#feed"); f.insertAdjacentHTML("beforeend", rowHtml(ev)); bindRows(f, true); if ($("#autoscroll").checked) f.scrollTop = f.scrollHeight;
}
function bindRows(root, lastOnly) {
  const rows = lastOnly ? [root.lastElementChild] : root.querySelectorAll(".row");
  rows.forEach((r) => r.addEventListener("click", () => {
    S.selEvent = +r.dataset.seq; const e = S.events.find((x) => x.seq === S.selEvent);
    $("#payload").textContent = JSON.stringify(e.data && Object.keys(e.data).length ? e.data : e, null, 2);
    document.querySelectorAll("#feed .row").forEach((x) => x.classList.toggle("sel", +x.dataset.seq === S.selEvent));
  }));
}

/* ------------------------------------------------------------------ chatbot */
$("#chat-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const inp = $("#chat-input"), q = inp.value.trim(); if (!q) return; inp.value = "";
  const log = $("#chat-log"); log.insertAdjacentHTML("beforeend", `<div class="msg user">${esc(q)}</div>`);
  const pending = document.createElement("div"); pending.className = "msg bot muted"; pending.textContent = "Thinking…"; log.appendChild(pending); log.scrollTop = log.scrollHeight;
  try {
    const r = await post("/api/chat", { question: q });
    pending.className = "msg bot";
    pending.innerHTML = `${esc(r.answer)}<div>${r.sources.map((s) => `<span class="src" title="${esc(s.title)}">${esc(s.source)} · ${s.score}</span>`).join("")}</div>
      <div class="muted" style="font-size:11px;margin-top:4px">groundedness ${r.groundedness} · ${r.cited ? "✓ cited" : "✕ no citation"} · ${r.mode}</div>`;
  } catch (err) { pending.className = "msg bot"; pending.textContent = "Error: " + err.message; }
  log.scrollTop = log.scrollHeight;
});

/* ------------------------------------------------------------------ review + runbook */
function renderReviewList() {
  const rows = S.incidents.filter((i) => i.hypotheses?.length || i.status === "awaiting_human");
  $("#review-list").innerHTML = rows.length ? `<table><tr><th>ID</th><th>Service</th><th>Status</th></tr>` + rows.map((i) =>
    `<tr class="click ${i.id === S.selInc ? "sel" : ""}" data-rv="${i.id}"><td>${i.id}</td><td>${i.service} · ${i.metric}</td><td><span class="tag ${i.status}">${i.status.replace("_", " ")}</span></td></tr>`).join("") + "</table>"
    : `<span class="muted">Nothing needs review. Run the “Payments bad deploy” scenario to see the full escalation path.</span>`;
  document.querySelectorAll("[data-rv]").forEach((r) => r.addEventListener("click", () => openReview(r.dataset.rv)));
}
async function openReview(id) {
  S.selInc = id; renderReviewList();
  const inc = await api("/api/incidents/" + id), box = $("#review-detail");
  const open = inc.status === "awaiting_human";
  const hyps = inc.hypotheses || [];
  box.className = "";
  box.innerHTML = `<div><b>${inc.id}</b> · ${inc.service} ${inc.metric} <span class="tag ${inc.status}">${inc.status.replace("_", " ")}</span></div>
    <p>${esc(inc.summary)}</p>
    <div class="tl">${inc.timeline.slice(-8).map((t) => `<div>${new Date(t.ts * 1000).toLocaleTimeString([], { hour12: false })} · ${t.agent}: ${esc(t.text)}</div>`).join("")}</div>
    <p class="muted">${esc(inc.reconstruction || "")}</p>
    ${hyps.map((h, i) => `<label class="hyp ${i === 0 ? "sel" : ""}" data-h="${i}"><input type="radio" name="hyp" value="${i}" ${i === 0 ? "checked" : ""} ${open ? "" : "disabled"}>
      <b>${h.category}</b> <span class="muted">· confidence ${(h.confidence * 100).toFixed(0)}%</span>
      <div class="bar"><div style="width:${h.confidence * 100}%"></div></div><div>${esc(h.cause)}</div>
      <div class="muted">Fix: ${esc(h.proposed_fix)} ${h.proposed_action ? `<span class="tag">${h.proposed_action}</span>` : ""}</div>
      <div>${(h.evidence_refs || []).map((r) => `<span class="ref">${esc(r.length > 34 ? r.slice(0, 34) + "…" : r)}</span>`).join("")}</div>
      <div class="muted">Prevention: ${(h.prevention || []).map(esc).join("; ")}</div></label>`).join("")}
    ${open ? `<div class="form-grid"><label class="full">Notes<textarea id="rv-notes" placeholder="Reasoning, follow-ups…"></textarea></label>
      <label><span><input type="checkbox" id="rv-exec" checked> Execute proposed fix (simulated)</span></label>
      <label><span><input type="checkbox" id="rv-addrb" checked> Add known fix to runbook</span></label></div>
      <div id="rv-rb"></div>
      <button class="btn" id="rv-approve">Approve</button> <button class="btn danger" id="rv-reject">Reject</button> <span id="rv-msg" class="muted"></span>`
      : inc.human ? `<p class="muted">Human decision: <b>${inc.human.decision}</b> ${inc.human.runbook_added ? "· runbook entry " + inc.human.runbook_added : ""} ${esc(inc.human.notes || "")}</p>` : ""}`;
  if (!open) return;
  const prefill = () => {
    const h = hyps[+(document.querySelector("input[name=hyp]:checked")?.value || 0)];
    $("#rv-rb").innerHTML = ""; $("#rv-rb").appendChild(rbForm({ title: `${inc.service} ${inc.metric}: ${h.category.replace(/_/g, " ")}`, service: inc.service, metric: inc.metric,
      action: h.proposed_action || "restart", tags: [h.category, inc.metric].join(", "), body: `${h.proposed_fix}\n\nPrevention: ${(h.prevention || []).join("; ")}` }).el);
    document.querySelectorAll(".hyp").forEach((x) => x.classList.toggle("sel", x.querySelector("input").checked));
  };
  document.querySelectorAll("input[name=hyp]").forEach((r) => r.addEventListener("change", prefill)); prefill();
  $("#rv-addrb").addEventListener("change", (e) => ($("#rv-rb").hidden = !e.target.checked));
  const submit = async (decision) => {
    const msg = $("#rv-msg"); msg.textContent = "Working…"; $("#rv-approve").disabled = $("#rv-reject").disabled = true;
    try {
      const rb = decision === "approve" && $("#rv-addrb").checked ? readRb($("#rv-rb")) : null;
      await post(`/api/incidents/${id}/review`, { decision, hypothesis_index: +document.querySelector("input[name=hyp]:checked").value, notes: $("#rv-notes").value, execute: $("#rv-exec").checked, runbook_entry: rb });
      await refreshIncidents(); await loadRunbook(); openReview(id);
    } catch (err) { msg.textContent = "Error: " + err.message; $("#rv-approve").disabled = $("#rv-reject").disabled = false; }
  };
  $("#rv-approve").addEventListener("click", () => submit("approve")); $("#rv-reject").addEventListener("click", () => submit("reject"));
}
function rbForm(v) {
  const el = document.createElement("div"); el.className = "form-grid rbf";
  el.innerHTML = `<label>Title<input data-f="title" value="${esc(v.title)}"></label>
    <label>Action<select data-f="action">${["restart", "rollback", "clear_disk", "increase_pool"].map((a) => `<option ${a === v.action ? "selected" : ""}>${a}</option>`).join("")}</select></label>
    <label>Service<select data-f="service">${S.services.map((s) => `<option ${s === v.service ? "selected" : ""}>${s}</option>`).join("")}</select></label>
    <label>Metric<select data-f="metric">${Object.keys(S.thr.metrics).map((m) => `<option ${m === v.metric ? "selected" : ""}>${m}</option>`).join("")}</select></label>
    <label class="full">Tags (comma separated)<input data-f="tags" value="${esc(v.tags)}"></label>
    <label class="full">Symptoms &amp; fix steps<textarea data-f="body">${esc(v.body)}</textarea></label>`;
  return { el };
}
function readRb(root) {
  const g = (f) => root.querySelector(`[data-f=${f}]`).value;
  return { title: g("title"), action: g("action"), service: g("service"), metric: g("metric"), tags: g("tags").split(",").map((t) => t.trim()).filter(Boolean), body: g("body") };
}
function buildNewRb() {
  const box = $("#new-rb"); box.appendChild(rbForm({ title: "", service: "orders", metric: "latency_p99", action: "restart", tags: "", body: "" }).el);
  const btn = document.createElement("button"); btn.className = "btn"; btn.textContent = "Save entry"; const msg = document.createElement("span"); msg.className = "muted";
  btn.addEventListener("click", async () => { try { await post("/api/runbook", readRb(box)); msg.textContent = " Saved."; loadRunbook(); } catch (e) { msg.textContent = " Error: " + e.message; } });
  box.append(btn, msg);
}
async function loadRunbook() {
  const rb = await api("/api/runbook");
  $("#runbook-list").innerHTML = `<table><tr><th>ID</th><th>Title</th><th>Service · metric</th><th>Action</th><th>Source</th></tr>` + rb.map((e) =>
    `<tr class="click" data-rb="${esc(e.id)}"><td>${esc(e.id)}</td><td>${esc(e.title)}</td><td>${e.service} · ${e.metric}</td><td><span class="tag">${e.action}</span></td><td>${e.source === "human" ? "☺ human" : "seed"}</td></tr>
     <tr hidden id="rbb-${esc(e.id)}"><td colspan="5" class="muted" style="white-space:pre-wrap">${esc(e.body)}</td></tr>`).join("") + "</table>";
  document.querySelectorAll("[data-rb]").forEach((r) => r.addEventListener("click", () => { const b = document.getElementById("rbb-" + r.dataset.rb); b.hidden = !b.hidden; }));
}

/* ------------------------------------------------------------------ KPIs */
const KPI_TITLES = { observability: "Observability agent", sre: "SRE agent", rca: "RCA agent", chatbot: "RAG chatbot" };
function kpiTarget(t, unit) { return t ? `target ${t.dir === "min" ? "≥" : "≤"} ${t.target}${unit ? " " + unit : ""}` : ""; }
async function loadKpis() {
  const k = await api("/api/kpis");
  $("#kpi-meta").textContent = `${k.incidents} incidents evaluated · ${k.mode === "mock" ? "mock LLM" : k.model} · quality KPIs scored against synthetic ground truth`;
  $("#kpi-grid").innerHTML = Object.entries(k.agents).map(([agent, list]) => `<div class="panel"><h3>${KPI_TITLES[agent]}</h3>` +
    ["system", "process", "quality"].map((cat) => { const items = list.filter((x) => x.category === cat); return items.length ? `<div class="kpi-cat">${cat}</div>` + items.map((x) =>
      `<div class="kpi"><div>${esc(x.label)}<div class="tg">${kpiTarget(x.target, x.unit)}</div></div><div><div class="v">${x.value == null ? "–" : x.value}<span class="muted" style="font-size:11px"> ${esc(x.unit)}</span></div><div class="tg st ${x.status}">${ICON[x.status] || "–"} ${x.status === "ok" ? "on target" : x.status === "warn" ? "near" : x.status === "bad" ? "off target" : "no data"}</div></div></div>`).join("") : ""; }).join("") + "</div>").join("");
}

boot().catch((e) => { document.body.insertAdjacentHTML("afterbegin", `<pre style="color:#f66;padding:20px">UI failed to start: ${esc(e.message)}</pre>`); });

// firstline console: one WebSocket; the pipeline track, the board, the live rail, the inbox.

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const ago = (ts) => {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleDateString([], { day: "numeric", month: "short" });
};
const num = (n) => Math.round(n || 0).toLocaleString();
const pct = (x) => `${Math.round((x || 0) * 100)}%`;
const api = async (path, opts = {}) => {
  const r = await fetch(path, { headers: { "content-type": "application/json" }, ...opts });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return r.headers.get("content-type")?.includes("json") ? r.json() : r.text();
};
const post = (path, body) => api(path, { method: "POST", body: JSON.stringify(body) });

function toast(text, action) {
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = text;
  if (action) {
    const b = document.createElement("button");
    b.textContent = action.label;
    b.onclick = () => { action.run(); el.remove(); };
    el.appendChild(b);
  }
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), action ? 7000 : 3200);
}

// ---------------------------------------------------------------- vocabulary (one name per thing)

const TIER = {
  cache: { name: "Seen before", color: "var(--t-cache)" },
  rule: { name: "Rules", color: "var(--t-rule)" },
  model: { name: "Local model", color: "var(--t-model)" },
  judge: { name: "Judge", color: "var(--t-judge)" },
  human: { name: "You", color: "var(--t-human)" },
  fallback: { name: "Fallback", color: "var(--t-cache)" },
};
const VERDICT = { ok: "OK", warning: "Warning", error: "Error", pending: "Waiting for the judge" };
const KIND = { code: "Code bug", infra: "Infrastructure" };
const COLUMNS = [
  { id: "new", name: "New", statuses: ["grouping", "new"] },
  { id: "queued", name: "Queued", statuses: ["queued"] },
  { id: "fixing", name: "Fixing", statuses: ["priming", "fixing"] },
  { id: "review", name: "Ready for review", statuses: ["review"] },
  { id: "needs", name: "Needs you", statuses: ["needs_human", "no_fix"] },
  { id: "closed", name: "Closed", statuses: ["done", "ignored", "merged"], closed: true },
];
const ACTIONS = {
  grouping: ["ignore", "close"], new: ["fix", "ignore", "close"], queued: ["cancel", "ignore"],
  priming: ["cancel"], fixing: ["cancel"], review: ["close", "fix"], needs_human: ["fix", "close", "ignore"], no_fix: ["close", "fix"],
  done: ["reopen", "fix"], ignored: ["reopen"], merged: ["reopen"],
};
const ACTION_NAME = { fix: "Send to the fixer", refix: "Run the fixer again", ignore: "Ignore", close: "Close ticket", reopen: "Reopen", cancel: "Stop the fix" };
const ACTION_DONE = { fix: "Sent to the fixer", refix: "Sent to the fixer again", ignore: "Ignored", close: "Ticket closed", reopen: "Reopened", cancel: "Fix stopped" };
const MESSAGE = {
  fix_ready: { name: "Fix ready", tag: "ok" }, needs_human: { name: "Needs you", tag: "warning" },
  not_fixing: { name: "Not being fixed", tag: "infra" }, new_error: { name: "New error", tag: "warning" },
  recurrence: { name: "Came back", tag: "error" }, merged: { name: "Merged", tag: "" }, grouped: { name: "Grouped", tag: "" },
};
const SUGGEST = {
  fix_ready: ["What did you change, and why there?", "Could this happen anywhere else?", "What should I check in review?"],
  needs_human: ["What stopped the fix?", "What do you need from me?", "Could this happen anywhere else?"],
  not_fixing: ["Why didn't you change the code?", "What should ops do about it?", "Could the code handle this better?"],
  new_error: ["What do you think causes this?", "Could this happen anywhere else?"],
  recurrence: ["Why did it come back?", "What did the first fix miss?"],
};
const MAX_LOGS = 600, MAX_DECISIONS = 120, MAX_AGENT = 400;

const state = {
  tickets: new Map(), logs: [], decisions: [], agents: new Map(), stats: null, config: {}, projects: [], names: {},
  logFilter: "", decFilter: "notable", paused: false, open: null, openTab: "overview", connected: false, prevTrack: {},
  view: "console", threads: [], threadFilter: "all", thread: null, entries: [], streaming: [], lastFocus: null,
};
const projectName = (id) => state.names[id] || id;

// ---------------------------------------------------------------- live connection

function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onopen = () => { state.connected = true; renderHealth(); };
  ws.onclose = () => { state.connected = false; renderHealth(); setTimeout(connect, 1500); };
  ws.onmessage = (m) => {
    const msg = JSON.parse(m.data);
    if (msg.type === "snapshot") snapshot(msg.data);
    else if (msg.type === "batch") batch(msg.events);
  };
}

function snapshot(d) {
  state.config = d.config;
  state.projects = d.projects;
  state.names = Object.fromEntries(d.projects.map((p) => [p.id, p.name]));
  state.tickets = new Map(d.tickets.map((t) => [t.id, t]));
  state.logs = d.logs.map((l) => ({ ...l, verdict: l.verdict || "pending" }));
  state.decisions = d.fingerprints.filter((f) => f.verdict).slice(0, 40).map((f) => ({
    project: f.project, fp: f.fp, verdict: f.verdict, tier: f.tier, confidence: f.confidence, kind: f.kind,
    title: f.title || firstLine(f.sample), reason: f.reason, ts: f.last_seen,
  }));
  state.stats = d.stats;
  state.agents = new Map(Object.entries(d.agents || {}).map(([k, v]) => [+k, v]));
  const opts = d.projects.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
  $("#logProject").innerHTML = `<option value="">All projects</option>${opts}`;
  $("#memProject").innerHTML = `<option value="">Choose a project…</option>${opts}`;
  setUnread(d.unread || 0);
  if (state.view === "inbox") loadThreads();
  if (state.thread) renderThread(false); // project names are known now
  renderHealth(); renderTrack(); renderBoard(); renderLogs(); renderDecisions();
}

function batch(events) {
  const dirty = new Set();
  for (const e of events) {
    const d = e.data;
    switch (e.type) {
      case "log":
        state.logs.push({ ...d, verdict: "pending", fresh: true });
        dirty.add("logs");
        break;
      case "triage":
        for (const id of d.log_ids || []) {
          const l = findLog(id);
          if (l) { l.verdict = d.verdict; l.tier = d.tier; }
        }
        if (d.first || d.verdict === "pending") { upsertDecision(d, e.ts); dirty.add("dec"); }
        dirty.add("logs");
        break;
      case "ticket":
        state.tickets.set(d.id, { ...d, _arrive: !state.tickets.has(d.id) });
        dirty.add("board");
        if (state.open === d.id) refreshDrawer(false);
        break;
      case "ticket_event":
        if (state.open === d.ticket_id && state.openTab === "timeline") refreshDrawer(false);
        break;
      case "agent": {
        const list = state.agents.get(d.ticket_id) || [];
        list.push(d);
        if (list.length > MAX_AGENT) list.splice(0, list.length - MAX_AGENT);
        state.agents.set(d.ticket_id, list);
        dirty.add("board");
        if (state.open === d.ticket_id && state.openTab === "agent") appendAgentStep(d);
        break;
      }
      case "judge":
        if (state.stats) Object.assign(state.stats.triage.judge, { state: d.state, last_batch: d.items, last_error: d.error || null });
        if (d.error) toast(`The judge could not answer: ${d.error.slice(0, 120)}`);
        dirty.add("track");
        break;
      case "inbox": onInbox(d); break;
      case "chat_stream": onChatStream(d); break;
      case "stats": state.stats = d; dirty.add("track"); break;
      case "fixer": if (state.stats) { state.stats.fixer = d; dirty.add("track"); dirty.add("board"); } break;
      case "system": toast(d.text); break;
    }
  }
  if (state.logs.length > MAX_LOGS) state.logs.splice(0, state.logs.length - MAX_LOGS);
  if (dirty.has("logs")) renderLogs();
  if (dirty.has("dec")) renderDecisions();
  if (dirty.has("board")) renderBoard();
  if (dirty.has("track")) renderTrack();
}

function findLog(id) {
  for (let i = state.logs.length - 1; i >= 0; i--) if (state.logs[i].id === id) return state.logs[i];
  return null;
}
function upsertDecision(d, ts) {
  const key = `${d.project}:${d.fp}`;
  const i = state.decisions.findIndex((x) => `${x.project}:${x.fp}` === key);
  const prev = i >= 0 ? state.decisions.splice(i, 1)[0] : null;
  const sample = prev?.title || findLog((d.log_ids || [])[0])?.text;
  state.decisions.unshift({ ...prev, ...d, title: d.title || prev?.title || firstLine(sample), ts, fresh: true });
  if (state.decisions.length > MAX_DECISIONS) state.decisions.length = MAX_DECISIONS;
}
const firstLine = (s) => String(s || "").split("\n")[0].replace(/^\S+ \S+ (INFO|DEBUG|WARNING|WARN|ERROR)\s*/, "").slice(0, 200);

// ---------------------------------------------------------------- header + pipeline track

const CLI_NAME = { claude: "Claude Code", codex: "Codex CLI", copilot: "Copilot CLI", pi: "Pi", systemone: "SystemOne", none: "no judge" };
const cliName = (id) => CLI_NAME[id] || id;

function agentsSignal() {
  const c = state.config;
  const roles = [["Triage", c.judge_provider], ["Fixer", c.fixer_provider], ["Chat", c.chat_provider]].filter(([, p]) => p);
  if (!roles.length) return "";
  const same = roles.every(([, p]) => p === roles[0][1]);
  const text = same ? `Agents on ${cliName(roles[0][1])}` : roles.map(([r, p]) => `${r}: ${cliName(p)}`).join(", ");
  return `<span class="sig" title="Set agent: in firstline.yaml to switch">${esc(text)}</span>`;
}

function renderHealth() {
  const gh = state.config.github_token;
  $("#health").innerHTML = [
    state.connected ? `<span class="sig ok"><i></i>Live</span>` : `<span class="sig bad"><i></i>Reconnecting</span>`,
    agentsSignal(),
    gh ? `<span class="sig ok"><i></i>Pull requests on GitHub</span>` : `<span class="sig warn" title="Set GITHUB_TOKEN to open pull requests"><i></i>Fixes stay on local branches</span>`,
  ].join("");
}

function renderTrack() {
  const s = state.stats;
  if (!s) return;
  const c = s.counters || {};
  const t = s.tickets || {};
  const open = ["grouping", "new", "queued", "priming", "fixing", "review", "needs_human", "no_fix"].reduce((a, k) => a + (t[k] || 0), 0);
  const needYou = (t.needs_human || 0) + (t.no_fix || 0);
  const j = s.triage.judge;
  const f = s.fixer;
  const totalTier = Object.keys(TIER).reduce((a, k) => a + (c[`tier.${k}`] || 0), 0) || 1;
  const running = f.running.map((id) => state.tickets.get(id)).filter(Boolean);
  const fixingDetail = f.paused_until ? `Paused by a usage limit until ${clock(f.paused_until)}`
    : running.length ? `#${running[0].id} ${running[0].title}` : (t.queued ? `${t.queued} queued` : "Waiting for code errors");
  const triageDetail = j.state === "judging" ? `The judge is reading ${j.last_batch} new kinds of line`
    : s.triage.pending ? `${s.triage.pending} waiting for the judge` : `The judge has been asked ${num(c["judge.calls"])} times`;
  const stations = [
    { key: "in", name: "Logs in", v: num(s.lines), unit: "lines", detail: `From ${state.projects.length} projects`, cls: state.connected ? "live" : "" },
    {
      key: "triage", name: "Triage", v: s.saved_pct == null ? "–" : `${s.saved_pct}%`, unit: "decided without the LLM", detail: triageDetail,
      cls: j.state === "judging" ? "agent" : "live",
      extra: `<div class="tiers" aria-hidden="true">${Object.entries(TIER).map(([k, d]) => `<span style="width:${(100 * (c[`tier.${k}`] || 0)) / totalTier}%;background:${d.color}"></span>`).join("")}</div>
        <div class="legend">${Object.entries(TIER).filter(([k]) => c[`tier.${k}`]).map(([k, d]) => `<span><i style="background:${d.color}"></i>${d.name} ${num(c[`tier.${k}`])}</span>`).join("")}</div>`,
    },
    { key: "err", name: "Errors", v: num(c["verdict.error"]), unit: "lines", detail: `${num(c["verdict.warning"])} warnings` },
    { key: "tickets", name: "Tickets", v: num(open), unit: "open", detail: needYou ? `${needYou} need you` : `${t.new || 0} new`, cls: needYou ? "alert" : "" },
    { key: "fixing", name: "Fixing", v: f.paused_until ? "Paused" : running.length ? num(running.length) : "Idle", detail: fixingDetail, cls: running.length ? "agent" : f.paused_until ? "alert" : "" },
    { key: "review", name: "Ready for review", v: num(t.review), unit: t.review === 1 ? "fix" : "fixes", detail: t.review ? "Waiting for you in the inbox" : "Nothing to review", cls: t.review ? "live" : "" },
  ];
  $("#track").innerHTML = stations.map((st) => {
    const changed = state.prevTrack[st.key] !== undefined && state.prevTrack[st.key] !== st.v;
    state.prevTrack[st.key] = st.v;
    return `<div class="station ${st.cls || ""}${changed ? " tick" : ""}">
      <span class="node" aria-hidden="true"></span>
      <h3>${st.name}</h3>
      <div class="v">${esc(st.v)}${st.unit ? `<small>${esc(st.unit)}</small>` : ""}</div>
      ${st.extra || ""}<p title="${esc(st.detail)}">${esc(st.detail)}</p></div>`;
  }).join("");
  $("#triageMeta").textContent = s.triage.pending ? `${s.triage.pending} waiting for the judge` : "";
}

// ---------------------------------------------------------------- board

function renderBoard() {
  const showClosed = $("#showClosed").checked;
  const tickets = [...state.tickets.values()];
  $("#board").innerHTML = COLUMNS.filter((c) => showClosed || !c.closed).map((c) => {
    const items = tickets.filter((t) => c.statuses.includes(t.status)).sort((a, b) => b.last_seen - a.last_seen);
    const empty = { new: "No new errors.", queued: "Nothing waiting.", fixing: "The fixer is idle.", review: "No fixes to review.", needs: "Nothing needs you.", closed: "Nothing closed yet." }[c.id];
    return `<section class="col ${c.id}${items.length ? " has" : ""}" aria-label="${c.name}">
      <div class="col-head"><h3>${c.name}</h3><span class="n">${items.length}</span></div>
      <div class="col-body">${items.map(card).join("") || `<p class="col-empty">${empty}</p>`}</div></section>`;
  }).join("");
  for (const t of tickets) t._arrive = false;
}

function card(t) {
  const working = t.status === "priming" || t.status === "fixing";
  const notes = [];
  if (t.status === "grouping") notes.push("Checking for duplicates");
  if (t.status === "merged") notes.push(`Merged into #${t.duplicate_of}`);
  if (t.status === "ignored") notes.push("Ignored");
  if (t.status === "no_fix") notes.push("No code change");
  if (t.recurrence_of) notes.push(`Came back after #${t.recurrence_of}`);
  if (t.pr_url) notes.push(t.pr_url.includes("/pull/") ? "Pull request open" : "Branch pushed");
  else if (t.branch && !working) notes.push("On a local branch");
  let live = "";
  if (working) {
    const steps = (state.agents.get(t.id) || []).filter((m) => m.kind === "tool_use").slice(-2);
    live = `<div class="live"><span class="now">${t.status === "priming" ? "Reading the codebase" : "Diagnosing and fixing"}</span>
      ${steps.map((m) => `<code>${esc(m.tool)} ${esc(m.input || "")}</code>`).join("")}</div>`;
  }
  return `<button type="button" class="card${working ? " working" : ""}${t._arrive ? " arrive" : ""}" data-id="${t.id}">
    <span class="top"><span>#${t.id} in ${esc(projectName(t.project))}</span><span>${ago(t.last_seen)}</span></span>
    <span class="title">${esc(t.title)}</span>
    <span class="meta"><span class="tag ${t.kind === "infra" ? "infra" : ""}">${KIND[t.kind] || t.kind}</span>
      ${t.severity === "critical" ? `<span class="tag critical">Critical</span>` : ""}
      <span>Seen ${num(t.occurrences)} ${t.occurrences === 1 ? "time" : "times"}</span>
      ${notes.map((n) => `<span>${esc(n)}</span>`).join("")}</span>${live}</button>`;
}
$("#board").addEventListener("click", (e) => { const c = e.target.closest(".card"); if (c) openTicket(+c.dataset.id, c); });
$("#showClosed").onchange = renderBoard;
setInterval(renderBoard, 30_000); // keep "min ago" honest

// ---------------------------------------------------------------- live logs

function renderLogs() {
  if (state.paused) return;
  const list = $("#logList");
  const proj = $("#logProject").value, vf = state.logFilter;
  const rows = state.logs.filter((l) => (!proj || l.project === proj)
    && (!vf || (vf === "error" ? l.verdict === "error" : l.verdict === "error" || l.verdict === "warning")));
  const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
  list.innerHTML = rows.slice(-400).map((l) => {
    const lines = String(l.text).split("\n");
    const rest = lines.length > 1 ? `<span class="more"> and ${lines.length - 1} more lines</span>\n${esc(lines.slice(1).join("\n"))}` : "";
    const label = `${VERDICT[l.verdict] || l.verdict}${l.tier ? `, decided by ${TIER[l.tier]?.name || l.tier}` : ""}`;
    // The time has its own column: drop the logger's timestamp so the message itself is visible.
    const head = lines[0].replace(/^\[?\d{4}-\d{2}-\d{2}[T ][\d:.,]+Z?\]?\s*/, "");
    return `<div class="log v-${l.verdict}${l.fresh ? " fresh" : ""}" title="${esc(label)}">
      <span class="t">${clock(l.ts)}</span><span class="p">${esc(projectName(l.project))}</span>
      <span class="x">${esc(head)}${rest}</span></div>`;
  }).join("") || `<p class="empty">${state.logs.length ? "No lines match this filter." : "Waiting for log lines. Projects send them by file or to POST /api/ingest."}</p>`;
  for (const l of state.logs) l.fresh = false;
  if (atBottom) list.scrollTop = list.scrollHeight;
  $("#logJump").hidden = atBottom;
}
$("#logList").addEventListener("click", (e) => e.target.closest(".log")?.classList.toggle("open"));
$("#logList").addEventListener("scroll", () => {
  const l = $("#logList");
  if (l.scrollHeight - l.scrollTop - l.clientHeight < 40) $("#logJump").hidden = true;
});
$("#logJump").onclick = () => { const l = $("#logList"); l.scrollTop = l.scrollHeight; $("#logJump").hidden = true; };
$("#logProject").onchange = renderLogs;
document.querySelector(".logs-pane .seg").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-lf]");
  if (!b) return;
  state.logFilter = b.dataset.lf;
  for (const x of b.parentElement.children) x.setAttribute("aria-pressed", String(x === b));
  renderLogs();
});
$("#logPause").onclick = () => {
  state.paused = !state.paused;
  $("#logPause").setAttribute("aria-pressed", String(state.paused));
  $("#logPause").textContent = state.paused ? "Paused" : "Pause";
  if (!state.paused) renderLogs();
};

// ---------------------------------------------------------------- triage decisions

// "Worth a look": anything that isn't routine — not OK, or decided by the judge or by you.
const notable = (d) => d.verdict !== "ok" || d.tier === "judge" || d.tier === "human";
function renderDecisions() {
  const rows = state.decFilter === "all" ? state.decisions : state.decisions.filter(notable);
  $("#triageList").innerHTML = rows.map((d) => {
    const tier = TIER[d.tier] || { name: d.tier, color: "var(--ink-3)" };
    const pending = d.verdict === "pending";
    const by = pending ? `<span class="dot" style="background:${TIER.judge.color}"></span>Waiting for the judge`
      : `<span class="dot" style="background:${tier.color}"></span><span>Decided by <b>${esc(tier.name)}</b>${d.confidence != null ? `, ${pct(d.confidence)} sure` : ""}</span>`;
    const others = pending ? [] : ["ok", "warning", "error"].filter((v) => v !== d.verdict);
    return `<div class="dec${d.fresh ? " fresh" : ""}">
      <div class="row"><span class="tag ${d.verdict}">${pending ? "Pending" : VERDICT[d.verdict]}</span><span class="title" title="${esc(d.title)}">${esc(d.title || "Untitled")}</span></div>
      <div class="by">${by}<span>${esc(projectName(d.project))}</span>${d.kind && d.verdict === "error" ? `<span>${KIND[d.kind]}</span>` : ""}
        ${others.length ? `<span class="fix" data-p="${esc(d.project)}" data-fp="${esc(d.fp)}">Wrong? ${others.map((v) => `<button type="button" data-v="${v}">${VERDICT[v]}</button>`).join("")}</span>` : ""}</div>
      ${d.reason && !pending ? `<div class="why">${esc(d.reason)}</div>` : ""}</div>`;
  }).join("") || `<p class="empty">${state.decisions.length && state.decFilter !== "all"
    ? "Every recent decision was routine. Choose All to see them."
    : "Each new kind of line is decided once, by rules, the local model or the judge, and remembered after that."}</p>`;
  for (const d of state.decisions) d.fresh = false;
}
document.querySelector(".triage-pane .seg").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-df]");
  if (!b) return;
  state.decFilter = b.dataset.df;
  for (const x of b.parentElement.children) x.setAttribute("aria-pressed", String(x === b));
  renderDecisions();
});
$("#triageList").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-v]");
  if (!b) return;
  const box = b.closest(".fix");
  try {
    await post("/api/triage/correct", { project: box.dataset.p, fp: box.dataset.fp, verdict: b.dataset.v, kind: "code" });
    toast(`Marked as ${VERDICT[b.dataset.v].toLowerCase()}. The local model learns from this.`);
  } catch (err) { toast(`Could not save the correction: ${err.message}`); }
});

// ---------------------------------------------------------------- sheets (ticket, memory)

function openSheet(el, from) {
  state.lastFocus = from || document.activeElement;
  el.hidden = false;
  $("#scrim").hidden = false;
  el.querySelector("button.icon").focus();
}
function closeSheet(el) {
  el.hidden = true;
  if ($("#drawer").hidden && $("#memDrawer").hidden) $("#scrim").hidden = true;
  if (el.id === "drawer") state.open = null;
  state.lastFocus?.focus?.();
}
$("#scrim").onclick = () => { closeSheet($("#memDrawer")); closeSheet($("#drawer")); };
$("#dClose").onclick = () => closeSheet($("#drawer"));
$("#memClose").onclick = () => closeSheet($("#memDrawer"));
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!$("#memDrawer").hidden) closeSheet($("#memDrawer"));
  else if (!$("#drawer").hidden) closeSheet($("#drawer"));
});
function selectTab(nav, btn, attr = "aria-selected") {
  for (const x of nav.children) x.setAttribute(attr, String(x === btn));
}

function lifecycle(t) {
  const steps = [["Detected"], ["Fixing"], ["Ready for review"], ["Closed"]].map(([name]) => ({ name, cls: "" }));
  const upTo = (n, cls = "now", name) => {
    steps.forEach((s, i) => { s.cls = i < n ? "done" : i === n ? cls : ""; });
    if (name) steps[n].name = name;
  };
  switch (t.status) {
    case "grouping": upTo(0, "now", "Checking for duplicates"); break;
    case "new": t.kind === "infra" && !state.config.investigate_infra ? upTo(1, "stop", "Not sent to the fixer") : upTo(0); break;
    case "queued": upTo(1, "now", "Queued for the fixer"); break;
    case "priming": case "fixing": upTo(1); break;
    case "review": upTo(2); break;
    case "needs_human": upTo(1, "stop", "Needs you"); break;
    case "no_fix": upTo(2, "stop", "No code change needed"); break;
    case "ignored": upTo(1, "stop", "Ignored"); break;
    case "merged": upTo(1, "stop", `Merged into #${t.duplicate_of}`); break;
    case "done": upTo(4); break;
  }
  return steps.map((s) => `<li class="${s.cls}"${s.cls === "now" || s.cls === "stop" ? ' aria-current="step"' : ""}><i></i>${esc(s.name)}</li>`).join("");
}

let drawerData = null;
async function openTicket(id, from) {
  state.open = id;
  state.openTab = "overview";
  selectTab($("#dTabs"), $("#dTabs").querySelector('[data-tab="overview"]'));
  $("#dBody").innerHTML = "";
  openSheet($("#drawer"), from);
  await refreshDrawer(true);
}
$("#dTabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-tab]");
  if (!b) return;
  state.openTab = b.dataset.tab;
  selectTab($("#dTabs"), b);
  renderDrawerBody();
});

async function refreshDrawer(full) {
  const id = state.open;
  if (id == null) return;
  const d = await api(`/api/tickets/${id}`);
  if (state.open !== id) return;
  drawerData = d;
  const t = d.ticket;
  $("#dMeta").textContent = `#${t.id} in ${projectName(t.project)}, ${KIND[t.kind] || t.kind}`;
  $("#dTitle").textContent = t.title;
  $("#dLife").innerHTML = lifecycle(t);
  const acts = (ACTIONS[t.status] || []).map((a) => {
    const key = a === "fix" && ["review", "needs_human", "no_fix", "done"].includes(t.status) ? "refix" : a;
    const cls = a === "fix" ? "primary" : a === "cancel" ? "danger" : "";
    return `<button type="button" class="${cls}" data-a="${a}" data-k="${key}">${ACTION_NAME[key]}</button>`;
  }).join("");
  const pr = t.pr_url ? `<a href="${esc(t.pr_url)}" target="_blank" rel="noopener">${t.pr_url.includes("/pull/") ? "Open the pull request" : "Open a pull request"}</a>` : "";
  const branch = t.branch && !t.pr_url ? `<span class="branch">Fix on branch <code>${esc(t.branch)}</code></span>` : "";
  $("#dActions").innerHTML = acts + pr + branch;
  if (full || state.openTab !== "agent") renderDrawerBody();
}
$("#dActions").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-a]");
  if (!b || state.open == null) return;
  try {
    await post(`/api/tickets/${state.open}/action`, { action: b.dataset.a });
    toast(ACTION_DONE[b.dataset.k]);
  } catch (err) { toast(err.message); }
});

async function renderDrawerBody() {
  const body = $("#dBody");
  if (!drawerData) return;
  const t = drawerData.ticket;
  const r = t.result && typeof t.result === "object" ? t.result : null;
  switch (state.openTab) {
    case "overview": {
      let callout = "";
      if (t.status === "review") {
        const where = t.pr_url ? `<a href="${esc(t.pr_url)}" target="_blank" rel="noopener">Open the pull request</a>`
          : `Review it with <code>git diff ${esc(r?.base || "main")}...${esc(t.branch)}</code>.`;
        callout = `<div class="callout good"><h3>A fix is ready for review</h3><p>${esc(r?.summary || "")} ${where}</p></div>`;
      } else if (t.status === "needs_human") {
        callout = `<div class="callout warn"><h3>The fixer needs you</h3><p>${esc(r?.summary || t.error || "")}</p></div>`;
      } else if (t.status === "no_fix") {
        callout = `<div class="callout infra"><h3>The agent decided not to change the code</h3><p>${esc(r?.summary || "")}</p>${r?.ops_recommendation ? `<p><b>What operations should do:</b> ${esc(r.ops_recommendation)}</p>` : ""}</div>`;
      } else if (t.kind === "infra" && t.status === "new" && !state.config.investigate_infra) {
        callout = `<div class="callout infra"><h3>Not sent to the fixer</h3><p>This looks like an infrastructure problem, outside the code. Send it to the fixer anyway if the code should handle it better.</p></div>`;
      }
      const facts = [
        ["Seen", `${num(t.occurrences)} times, first ${new Date(t.first_seen * 1000).toLocaleString()}, last ${ago(t.last_seen)}`],
        ["Why it's a ticket", esc(t.reason || "–")],
        t.signature?.text ? ["Grouped by", `<code>${esc(t.signature.text)}</code>`] : null,
        r?.root_cause ? ["Root cause", esc(r.root_cause)] : null,
        r?.ops_recommendation ? ["For operations", esc(r.ops_recommendation)] : null,
        r?.related_risks ? ["Might also happen", esc(r.related_risks)] : null,
        r?.tests ? ["Tests", esc(r.tests)] : null,
        r ? ["Agent", `${esc(cliName(r.provider || ""))}, attempt ${r.attempt ?? "?"}, ${r.confidence != null ? pct(r.confidence) + " confident" : ""}${t.cost_usd ? `, $${t.cost_usd.toFixed(2)}` : ""}`] : null,
        t.recurrence_of ? ["History", `Came back after #${t.recurrence_of} was closed`] : null,
      ].filter(Boolean);
      body.innerHTML = `${callout}<dl class="facts">${facts.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>
        ${r?.diff_stat ? `<h3 class="section-title">Files changed</h3><pre>${esc(r.diff_stat)}</pre>` : ""}
        <h3 class="section-title">The error as logged</h3><pre>${esc(t.sample)}</pre>`;
      break;
    }
    case "report":
      body.innerHTML = t.report ? `<div class="prose">${markdown(t.report)}</div>` : `<p class="empty">The fixer writes a report when it finishes. Send the ticket to the fixer to get one.</p>`;
      break;
    case "diff": {
      const diff = drawerData.attempts.length ? await api(`/api/tickets/${t.id}/diff`) : "";
      body.innerHTML = diff ? `<pre class="diff">${diffHtml(diff)}</pre>` : `<p class="empty">No changes yet.</p>`;
      break;
    }
    case "agent": {
      const msgs = drawerData.attempts.length ? await api(`/api/tickets/${t.id}/stream`) : [];
      body.innerHTML = `<div class="agentlog" id="dAgent">${agentLog(msgs) || `<p class="empty">The fixer hasn't worked on this ticket yet.</p>`}</div>`;
      body.scrollTop = body.scrollHeight;
      break;
    }
    case "timeline":
      body.innerHTML = `<ol class="timeline">${drawerData.events.map((e) => `<li><time>${clock(e.ts)}</time><span>${linkify(esc(e.text))}</span></li>`).join("")}</ol>`;
      break;
  }
}

let lastPhase = null;
function agentLog(msgs) {
  lastPhase = null;
  return msgs.map(stepHtml).join("");
}
function stepHtml(m) {
  let head = "";
  if (m.phase !== lastPhase) { lastPhase = m.phase; head = `<p class="phase">${m.phase === "prime" ? "Reading the codebase" : "Diagnosing and fixing"}</p>`; }
  const time = `<time>${clock(m.ts)}</time>`;
  switch (m.kind) {
    case "tool_use": return `${head}<div class="step tool">${time}<span><b>${esc(m.tool)}</b> ${esc(m.input || "")}</span></div>`;
    case "tool_result": return m.output ? `${head}<div class="step out${m.is_error ? " err" : ""}">${time}<span>${esc(m.output.slice(0, 600))}</span></div>` : head;
    case "thinking": return `${head}<div class="step think">${time}<span>${esc(m.text.slice(0, 600))}</span></div>`;
    case "system": return `${head}<div class="step sys">${time}<span>${esc(m.text)}</span></div>`;
    default: return m.text ? `${head}<div class="step say">${time}<span>${esc(m.text)}</span></div>` : head;
  }
}
function appendAgentStep(m) {
  const box = document.getElementById("dAgent");
  if (!box) return;
  box.querySelector(".empty")?.remove();
  box.insertAdjacentHTML("beforeend", stepHtml(m));
  $("#dBody").scrollTop = $("#dBody").scrollHeight;
}
const linkify = (s) => s.replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" rel="noopener">$1</a>');

function diffHtml(d) {
  return d.split("\n").map((l) => {
    const e = esc(l);
    if (l.startsWith("diff --git") || l.startsWith("+++") || l.startsWith("---")) return `<span class="file">${e}</span>`;
    if (l.startsWith("@@")) return `<span class="hunk">${e}</span>`;
    if (l.startsWith("+")) return `<span class="add">${e}</span>`;
    if (l.startsWith("-")) return `<span class="del">${e}</span>`;
    return e;
  }).join("\n");
}

function markdown(src) {
  const out = [];
  const lines = String(src).replace(/\r/g, "").split("\n");
  let i = 0, list = null, para = [];
  const inline = (s) => esc(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
    .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>');
  const flushPara = () => { if (para.length) { out.push(`<p>${inline(para.join(" "))}</p>`); para = []; } };
  const flushList = () => { if (list) { out.push(`<${list.tag}>${list.items.map((x) => `<li>${inline(x)}</li>`).join("")}</${list.tag}>`); list = null; } };
  while (i < lines.length) {
    const l = lines[i];
    if (l.startsWith("```")) {
      flushPara(); flushList();
      const code = [];
      i++;
      while (i < lines.length && !lines[i].startsWith("```")) code.push(lines[i++]);
      out.push(`<pre><code>${esc(code.join("\n"))}</code></pre>`);
    } else if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(l)) {
      flushPara(); flushList(); out.push("<hr>");
    } else if (/^#{1,6} /.test(l)) {
      flushPara(); flushList();
      const n = Math.min(l.match(/^#+/)[0].length + 1, 4);
      out.push(`<h${n}>${inline(l.replace(/^#+ /, ""))}</h${n}>`);
    } else if (/^\s*([-*]|\d+\.) /.test(l)) {
      flushPara();
      const tag = /^\s*\d+\./.test(l) ? "ol" : "ul";
      if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
      list.items.push(l.replace(/^\s*([-*]|\d+\.) /, ""));
    } else if (!l.trim()) { flushPara(); flushList(); }
    else { flushList(); para.push(l); }
    i++;
  }
  flushPara(); flushList();
  return out.join("\n");
}

// ---------------------------------------------------------------- views

function setView(v) {
  state.view = v;
  for (const b of document.querySelectorAll(".switch button")) b.setAttribute("aria-pressed", String(b.dataset.view === v));
  $("#consoleView").hidden = v !== "console";
  $("#inboxView").hidden = v !== "inbox";
  if (v === "inbox") loadThreads();
  history.replaceState(null, "", v === "inbox" ? (state.thread ? `#inbox/${state.thread.id}` : "#inbox") : location.pathname);
}
document.querySelector(".switch").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-view]");
  if (b) setView(b.dataset.view);
});

function setUnread(n) {
  const b = $("#unreadBadge");
  b.hidden = !n;
  b.textContent = n;
  b.setAttribute("aria-label", `${n} unread`);
  document.title = n ? `(${n}) firstline` : "firstline";
}

// ---------------------------------------------------------------- inbox

async function loadThreads() {
  const d = await api(`/api/inbox?archived=${state.threadFilter === "archived"}`);
  state.threads = state.threadFilter === "unread" ? d.threads.filter((t) => t.unread) : d.threads;
  setUnread(d.unread);
  renderThreads();
}
document.querySelector(".threads .seg").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-tf]");
  if (!b) return;
  state.threadFilter = b.dataset.tf;
  for (const x of b.parentElement.children) x.setAttribute("aria-pressed", String(x === b));
  loadThreads();
});

function renderThreads() {
  const empty = { all: "Nothing here yet. Fixes, errors that need you, and errors that won't be fixed arrive here.",
    unread: "You're all caught up.", archived: "Nothing archived." }[state.threadFilter];
  $("#threadList").innerHTML = state.threads.map((t) => {
    const m = MESSAGE[t.kind] || { name: t.kind, tag: "" };
    return `<button type="button" role="listitem" class="th${t.unread ? " unread" : ""}" data-id="${t.id}" aria-current="${state.thread?.id === t.id}">
      <span class="row1"><span class="tag ${m.tag}">${esc(m.name)}</span><span class="who">${ago(t.updated_at)}</span></span>
      <span class="title">${esc(t.title)}</span>
      <span class="who">#${t.ticket_id} in ${esc(projectName(t.project))}</span></button>`;
  }).join("") || `<p class="empty">${empty}</p>`;
}
$("#threadList").addEventListener("click", (e) => {
  const el = e.target.closest(".th");
  if (el) openThread(+el.dataset.id);
});

async function openThread(id) {
  const d = await api(`/api/inbox/${id}`);
  state.thread = d.thread;
  state.entries = d.entries;
  state.streaming = [];
  history.replaceState(null, "", `#inbox/${id}`);
  renderThread(true);
  renderThreads();
  if (d.thread.unread) post(`/api/inbox/${id}/state`, { unread: false });
}

function renderThread(scroll) {
  const th = state.thread;
  if (!th) return;
  $("#readerEmpty").hidden = true;
  for (const id of ["threadHead", "threadBody", "composer"]) $(`#${id}`).hidden = false;
  const t = state.tickets.get(th.ticket_id) || { status: th.ticket_status, kind: "code", id: th.ticket_id };
  const status = { review: "a fix is ready for review", needs_human: "it needs you", no_fix: "the agent decided against a code change", new: "it is new", done: "it is closed",
    merged: "it was merged into another ticket", fixing: "the fixer is on it", priming: "the fixer is on it",
    queued: "it is queued for the fixer", ignored: "it is ignored", grouping: "checking for duplicates" }[th.ticket_status] || th.ticket_status;
  const pr = th.pr_url ? `<a class="btnlink" href="${esc(th.pr_url)}" target="_blank" rel="noopener">${th.pr_url.includes("/pull/") ? "Open the pull request" : "Open a pull request"}</a>` : "";
  $("#threadHead").innerHTML = `<div class="line1"><div><p class="who">#${th.ticket_id} in ${esc(projectName(th.project))}, ${esc(status)}</p>
      <h2>${esc(th.title)}</h2></div>
      <div class="acts">${pr}<button type="button" data-act="ticket">Open ticket</button>
        <button type="button" data-act="memory">Project memory</button>
        <button type="button" class="quiet" data-act="unread">Mark as unread</button>
        <button type="button" class="quiet" data-act="archive">${th.archived ? "Move to inbox" : "Archive"}</button></div></div>
    <ol class="lifecycle" aria-label="Progress">${lifecycle({ ...t, status: th.ticket_status })}</ol>`;
  const body = $("#threadBody");
  const keep = !scroll && body.scrollHeight - body.scrollTop - body.clientHeight > 80 ? body.scrollTop : null;
  body.innerHTML = state.entries.map(entryHtml).join("") + thinkingHtml();
  body.scrollTop = keep ?? body.scrollHeight;
  const kind = [...state.entries].reverse().find((e) => e.role === "system")?.kind;
  const asked = new Set(state.entries.filter((e) => e.role === "developer").map((e) => e.body));
  $("#suggest").innerHTML = (SUGGEST[kind] || []).filter((q) => !asked.has(q)).map((q) => `<button type="button" data-q="${esc(q)}">${esc(q)}</button>`).join("");
  $("#composerSend").disabled = !!th.busy;
  $("#composerSend").textContent = th.busy ? "Answering…" : "Send";
}

function entryHtml(e) {
  const when = new Date(e.ts * 1000).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  if (e.role === "system") {
    const m = MESSAGE[e.kind] || { name: e.kind, tag: "" };
    // The summary above the "---" is always shown; the full report below it opens on request.
    const cut = e.body.indexOf("\n---\n");
    const summary = cut >= 0 ? e.body.slice(0, cut) : e.body;
    const report = cut >= 0 ? e.body.slice(cut + 5) : "";
    return `<article class="note ${esc(e.kind)}"><div class="head"><span class="tag ${m.tag}">${esc(m.name)}</span><h3>${esc(e.title || "")}</h3><time>${when}</time></div>
      <div class="body prose">${markdown(summary)}</div>
      ${report ? `<details class="report"><summary>Read the full report</summary><div class="prose">${markdown(report)}</div></details>` : ""}</article>`;
  }
  if (e.role === "developer") return `<div class="msg me"><p class="who">You, ${when}</p><div class="bubble">${esc(e.body)}</div></div>`;
  const cost = e.data?.cost_usd ? `, $${e.data.cost_usd.toFixed(2)}` : "";
  return `<div class="msg agent${e.kind === "error" ? " error" : ""}"><p class="who">Project agent, ${when}${cost}</p><div class="bubble prose">${markdown(e.body)}</div></div>`;
}

function thinkingHtml() {
  if (!state.thread?.busy) return "";
  const steps = state.streaming.filter((s) => s.kind === "tool_use").slice(-4);
  return `<div class="thinking" id="thinking"><span class="now">Looking into it</span>${steps.map((s) => `<code>${esc(s.tool)} ${esc(s.input || "")}</code>`).join("")}</div>`;
}

$("#threadHead").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-act]");
  const th = state.thread;
  if (!b || !th) return;
  const act = b.dataset.act;
  if (act === "ticket") openTicket(th.ticket_id, b);
  if (act === "memory") openMemory(th.project, b);
  if (act === "unread") {
    await post(`/api/inbox/${th.id}/state`, { unread: true });
    closeThread();
    toast("Marked as unread");
  }
  if (act === "archive") {
    await post(`/api/inbox/${th.id}/state`, { archived: !th.archived });
    const id = th.id, was = th.archived;
    closeThread();
    toast(was ? "Moved to the inbox" : "Archived", was ? null : { label: "Undo", run: async () => { await post(`/api/inbox/${id}/state`, { archived: false }); loadThreads(); } });
  }
});
function closeThread() {
  state.thread = null;
  for (const id of ["threadHead", "threadBody", "composer"]) $(`#${id}`).hidden = true;
  $("#readerEmpty").hidden = false;
  history.replaceState(null, "", "#inbox");
  loadThreads();
}

$("#suggest").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-q]");
  if (!b) return;
  $("#composerText").value = b.dataset.q;
  $("#composer").requestSubmit();
});
$("#composer").addEventListener("submit", async (e) => {
  e.preventDefault();
  const ta = $("#composerText");
  const text = ta.value.trim();
  if (!text || !state.thread || state.thread.busy) return;
  try {
    await post(`/api/inbox/${state.thread.id}/messages`, { text });
    ta.value = "";
    autosize();
  } catch (err) { toast(err.message); }
});
const autosize = () => { const ta = $("#composerText"); ta.style.height = "auto"; ta.style.height = `${Math.min(ta.scrollHeight, 180)}px`; };
$("#composerText").addEventListener("input", autosize);
$("#composerText").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#composer").requestSubmit(); }
});

function onInbox(d) {
  setUnread(d.unread);
  const th = d.thread;
  if (d.entry?.role === "system" && th?.unread) {
    const m = MESSAGE[d.entry.kind] || { name: d.entry.title };
    toast(`${m.name}: #${th.ticket_id} ${th.title.slice(0, 60)}`, { label: "Open", run: () => { setView("inbox"); openThread(th.id); } });
  }
  if (state.view === "inbox") loadThreads();
  if (state.thread && th && th.id === state.thread.id) {
    state.thread = th;
    if (d.entry && !state.entries.some((x) => x.id === d.entry.id)) state.entries.push(d.entry);
    if (!th.busy) state.streaming = [];
    renderThread(false);
  }
}
function onChatStream(d) {
  if (!state.thread || d.thread_id !== state.thread.id) return;
  state.streaming.push(d);
  const el = document.getElementById("thinking");
  if (el) el.outerHTML = thinkingHtml();
}

// ---------------------------------------------------------------- project memory

let memFiles = null;
async function openMemory(project, from) {
  try { memFiles = await api(`/api/memory/${encodeURIComponent(project)}`); }
  catch (err) { toast(`Could not open the project memory: ${err.message}`); return; }
  $("#memTitle").textContent = projectName(project);
  showMemFile("MEMORY.md");
  openSheet($("#memDrawer"), from);
}
function showMemFile(f) {
  selectTab($("#memTabs"), $("#memTabs").querySelector(`[data-f="${f}"]`));
  const text = (memFiles?.[f] || "").replace(/<!--[\s\S]*?-->/g, "").replace(/^# .*\n/, "");
  $("#memBody").innerHTML = text.trim() ? markdown(text) : `<p class="empty">Nothing recorded yet.</p>`;
}
$("#memTabs").addEventListener("click", (e) => { const b = e.target.closest("button[data-f]"); if (b) showMemFile(b.dataset.f); });
$("#memProject").onchange = (e) => { if (e.target.value) openMemory(e.target.value, e.target); e.target.value = ""; };

// ---------------------------------------------------------------- boot

connect();
// Deep links: #inbox, #inbox/<thread>, #ticket/<id>
const deep = location.hash.match(/^#inbox(?:\/(\d+))?/);
if (deep) { setView("inbox"); if (deep[1]) openThread(+deep[1]); }
const deepTicket = location.hash.match(/^#ticket\/(\d+)/);
if (deepTicket) openTicket(+deepTicket[1]);

"use strict";
/*
+==============================================================================+
|                  LLM LAB V2 — CORE LIFECYCLE & CHAT CONTROLLER               |
|                             assets/lab.js                                  |
+==============================================================================+
|  Production controller: talks only to /api/lab/* on the same origin. No CDN,
|  no mock fixture. Owns MODELS/selected model/LAST_STATUS, session history,
|  CHAT_GEN ownership, STREAMING/THINK_BUSY and every network request.
|
|  Visual telemetry is delegated to window.LabTelemetry (lab_telemetry.js);
|  chat themes are delegated to window.LabThemes (lab_themes.js). Neither of
|  those modules keeps a second copy of the model/session state.
+==============================================================================+
*/

const $ = (id) => document.getElementById(id);
// Never rejects: a network failure comes back as status 0 / body null, so one dropped request
// cannot strand a caller half-way (a stuck button, an init that never starts polling — LAB-07).
const api = (path, opts) => fetch(path, opts).then(async (r) => {
  let body = null;
  try { body = await r.json(); } catch (_) {}
  return { ok: r.ok, status: r.status, body };
}, () => ({ ok: false, status: 0, body: null }));

let MODELS = [];
let ACTIVE_ID = null;
let DEFAULT_ID = null;
let SESSION_ID = null;
let STREAMING = false;
let MESSAGES = [];           // conversation history (user/assistant)
let POLL_TIMER = null;
let THINK_BUSY = false;      // true while a thinking-toggle model relaunch is in flight
let CHAT_GEN = 0;            // bumped by New chat / opening a chat: an older in-flight reply is not ours
let LAST_STATUS = null;      // the last /api/lab/status body, for telemetry re-renders

// ---------- collapsibles ----------
document.querySelectorAll(".card-head.collapsible").forEach((head) => {
  head.addEventListener("click", () => {
    const target = $(head.dataset.target);
    if (!target) return;
    const open = target.classList.toggle("hidden");
    head.classList.toggle("open", !open);
  });
});

// ---------- status ----------
function setPulse(state, label) {
  const p = $("pulse");
  p.className = "pulse " + state;
  $("pulse-label").textContent = label;
}

// Unknown stays "?": null, missing, non-numeric, negative, or free VRAM reported against a zero total.
function vramReadout(free, total) {
  const num = (v) => (v == null || !Number.isFinite(Number(v)) ? null : Number(v));
  const vf = num(free), vt = num(total);
  const freeKnown = vf != null && vf >= 0 && !(vt != null && vt <= 0);
  return (freeKnown ? vf : "?") + (vt > 0 ? " / " + vt : "") + " MiB";
}

async function refreshStatus() {
  const { ok, body } = await api("/api/lab/status");
  if (!ok || !body) {
    // Backend unreachable or erroring: never keep showing a stale green 'ready' (LAB-07).
    LAST_STATUS = null;
    setPulse("offline", "unreachable");
    $("st-server").textContent = "unknown";
    $("st-server").className = "badge muted";
    $("st-ready").textContent = "?";
    $("st-ready").className = "badge muted";
    // The new gauge must not keep reporting the last known allocation as current: clear the
    // readout and hand the helper a null body so it renders the unavailable state.
    $("st-vram").textContent = "?";
    window.LabTelemetry?.updateVramGauge(null, null);
    $("chat-input").disabled = true;
    $("btn-send").disabled = true;
    window.LabTelemetry?.updateRuntimePills(null);
    return;
  }
  LAST_STATUS = body;
  ACTIVE_ID = body.active_model_id;
  const running = body.running, ready = body.ready;
  $("st-server").textContent = running ? "running" : "stopped";
  $("st-server").className = "badge " + (running ? "ok" : "muted");
  $("st-ready").textContent = ready ? "yes" : (running ? "starting…" : "no");
  $("st-ready").className = "badge " + (ready ? "ok" : running ? "warn" : "muted");
  $("st-model").textContent = body.active_model_id || "—";
  $("st-port").textContent = body.port || "—";
  $("st-pid").textContent = body.pid || "—";
  $("st-vram").textContent = vramReadout(body.vram_free_mib, body.vram_total_mib);

  window.LabTelemetry?.updateVramGauge(body, currentModel());
  window.LabTelemetry?.updateRuntimePills(body);

  if (ready) setPulse("online", "ready");
  else if (running) setPulse("starting", "starting");
  else setPulse("offline", "offline");

  // button + input enablement
  const cur = currentModel();
  const startable = !!(cur && cur.available);
  $("btn-stop").disabled = !running;
  $("btn-start").disabled = running || !startable;
  $("btn-switch").disabled = !running || !startable;
  if (!THINK_BUSY) {                                // don't fight an in-flight toggle
    const think = !!body.thinking;
    $("btn-think").disabled = !running;
    $("btn-think").classList.toggle("primary", think);
    $("btn-think").setAttribute("aria-pressed", think ? "true" : "false");
    $("think-state").textContent = running ? (think ? "ON" : "off") : "—";
  }
  const canChat = ready && !STREAMING;
  $("chat-input").disabled = !canChat;
  $("btn-send").disabled = !canChat;
}

function startPolling() {
  if (POLL_TIMER) return;
  POLL_TIMER = setInterval(refreshStatus, 3000);
}

// ---------- models ----------
async function loadModels() {
  const { body } = await api("/api/lab/models");
  if (!body) return;
  MODELS = body.models || [];
  ACTIVE_ID = body.active_model_id;
  DEFAULT_ID = body.default_model_id;
  const sel = $("model-select");
  const prev = sel.value;
  sel.innerHTML = "";
  MODELS.forEach((m) => {
    const opt = document.createElement("option");
    opt.value = m.id;
    let label = m.name || m.id;
    if (m.is_default) label += " ★";
    if (!m.available) label += " (unavailable)";
    opt.textContent = label;
    // Still selectable: an unavailable model must stay reachable in the spec editor so it can be
    // fixed and re-enabled (Start/Switch are disabled for it instead — LAB-04).
    sel.appendChild(opt);
  });
  // keep the operator's current choice across a reload (e.g. after Save), else the active
  // model, else the default, else the first available. Each candidate is checked on its own:
  // an id the list does not have (the "(external)" active id) must not block the fallbacks.
  const firstAvailable = (MODELS.find((m) => m.available) || {}).id;
  const wanted = [prev, ACTIVE_ID, DEFAULT_ID, firstAvailable]
    .find((id) => id && MODELS.some((m) => m.id === id));
  if (wanted) sel.value = wanted;
  renderModelMeta();
  renderSpec();
  const cur = currentModel();
  window.LabTelemetry?.updateTopHeader(cur);
  if (LAST_STATUS) window.LabTelemetry?.updateVramGauge(LAST_STATUS, cur);
}

function currentModel() {
  const id = $("model-select").value;
  return MODELS.find((m) => m.id === id) || null;
}

function renderModelMeta() {
  const m = currentModel();
  const el = $("model-meta");
  const nameEl = $("model-meta-name");
  if (!m) { el.innerHTML = ""; nameEl.textContent = ""; return; }
  // The operator must be able to read the FULL registry name: the select box truncates a long
  // label, so the name is rendered (and wrapped) above the tags, and the select carries it as a
  // title tooltip. Neither is hardcoded — both come from /api/lab/models.
  const fullName = m.name || m.id;
  $("model-select").title = fullName;
  nameEl.textContent = fullName;
  const tags = [];
  // Every registry value is operator/API-editable text: escape it all (stored XSS, LAB-03).
  if (m.params) tags.push(`<span class="tag">${escapeHtml(m.params)}</span>`);
  if (m.quant) tags.push(`<span class="tag">${escapeHtml(m.quant)}</span>`);
  if (m.vram_mib) tags.push(`<span class="tag">${escapeHtml(m.vram_mib)} MiB</span>`);
  if (m.recommended_ctx) tags.push(`<span class="tag">ctx ${escapeHtml(m.recommended_ctx)}</span>`);
  if (m.supports_tools) tags.push(`<span class="tag">tools</span>`);
  if (m.supports_vision) tags.push(`<span class="tag">vision</span>`);
  if (m.reasoning_format) tags.push(`<span class="tag">think:${escapeHtml(m.reasoning_format)}</span>`);
  if (m.engine === "vllm") tags.push(`<span class="tag">vLLM</span>`);
  if (!m.path_exists) tags.push(`<span class="tag bad">model missing</span>`);
  el.innerHTML = tags.join(" ") +
    (m.notes ? `<div class="model-meta-notes">${escapeHtml(m.notes)}</div>` : "");
}

// ---------- model spec editor ----------
const SPEC_FIELDS = [
  ["name", "text", "Name"],
  ["path", "text", "Model path (GGUF file / vLLM model dir)"],
  ["mmproj_path", "text", "mmproj path"],
  ["recommended_ctx", "number", "Context"],
  ["recommended_kv_quant", "text", "KV quant"],
  ["vram_mib", "number", "VRAM MiB"],
  ["recommended_n_cpu_moe", "number", "CPU MoE layers"],
  ["port", "number", "Port"],
  ["reasoning_format", "text", "Reasoning fmt"],
  ["supports_tools", "bool", "Supports tools"],
  ["supports_vision", "bool", "Supports vision"],
  ["available", "bool", "Available"],
];

function renderSpec() {
  const m = currentModel();
  const host = $("spec-fields");
  host.innerHTML = "";
  $("spec-summary").textContent = m ? m.id : "select a model";
  $("spec-summary").title = m ? m.id : "";          // the pill ellipsizes a long id
  if (!m) return;
  SPEC_FIELDS.forEach(([key, type, label]) => {
    const lab = document.createElement("label");
    lab.textContent = label;
    host.appendChild(lab);
    let input;
    if (type === "bool") {
      input = document.createElement("input");
      input.type = "checkbox";
      // `available` in /api/lab/models is DERIVED (gguf present AND not blocked); the editor must
      // show and save the stored flag, or an untouched Save writes available:false (LAB-04).
      input.checked = key === "available" ? m.registry_available !== false : !!m[key];
    } else {
      input = document.createElement("input");
      input.type = type;
      input.className = "input";
      input.value = m[key] == null ? "" : m[key];
    }
    input.dataset.key = key;
    input.dataset.type = type;
    host.appendChild(input);
  });
}

async function saveSpec() {
  const m = currentModel();
  if (!m) return;
  const fields = {};
  $("spec-fields").querySelectorAll("[data-key]").forEach((el) => {
    const key = el.dataset.key;
    fields[key] = el.dataset.type === "bool" ? el.checked : el.value;
  });
  setStatus("spec-status", "saving…", "");
  const { body, status } = await api("/api/lab/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model_id: m.id, fields }),
  });
  if (status === 200 && body && body.ok) {
    setStatus("spec-status", "saved.", "ok");
    await loadModels();
  } else {
    const errs = body && body.field_errors
      ? Object.entries(body.field_errors).map(([k, v]) => `${k}: ${v}`).join("; ")
      : (body && (body.detail || body.error)) || "save failed";
    setStatus("spec-status", errs, "err");
  }
}

// ---------- lifecycle ----------
function setStatus(id, text, cls) {
  const el = $(id);
  el.className = "op-status" + (cls ? " " + cls : "");
  el.textContent = text;
}

function lifecycleResult(elId, body, status) {
  if (status < 300 && body && body.ok) {
    setStatus(elId, "ok", "ok");
    return true;
  }
  let msg = (body && (body.error || body.detail)) || `HTTP ${status}`;
  if (body && body.start && body.start.error) msg = body.start.error;
  if (body && body.log_tail) {
    setStatus(elId, msg, "err");
    $(elId).innerHTML += `<pre>${escapeHtml(body.log_tail)}</pre>`;
    return false;
  }
  if (body && body.start && body.start.log_tail) {
    setStatus(elId, msg, "err");
    $(elId).innerHTML += `<pre>${escapeHtml(body.start.log_tail)}</pre>`;
    return false;
  }
  setStatus(elId, msg, "err");
  return false;
}

async function doStart() {
  const m = currentModel();
  if (!m) return;
  $("btn-start").disabled = true;
  setStatus("op-status", `starting ${m.id} (cold mmap can take 20–40s)…`, "");
  setPulse("starting", "starting");
  const { body, status } = await api("/api/lab/start", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model_id: m.id }),
  });
  lifecycleResult("op-status", body, status);
  await loadModels();
  await refreshStatus();
}

async function doStop() {
  $("btn-stop").disabled = true;
  setStatus("op-status", "stopping…", "");
  const { body, status } = await api("/api/lab/stop", { method: "POST" });
  lifecycleResult("op-status", body, status);
  await refreshStatus();
}

async function doSwitch() {
  const m = currentModel();
  if (!m) return;
  $("btn-switch").disabled = true;
  setStatus("op-status", `switching to ${m.id}…`, "");
  setPulse("starting", "switching");
  const { body, status } = await api("/api/lab/switch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model_id: m.id }),
  });
  lifecycleResult("op-status", body, status);
  await loadModels();
  await refreshStatus();
}

// Flip model reasoning on/off — RELAUNCHES the loaded model (seconds on llama.cpp, minutes on vLLM)
// so the change reaches every consumer incl. the live HoloChat pane. Shared state with HoloChat's
// "Thinking" button.
async function doThink() {
  const want = $("btn-think").getAttribute("aria-pressed") !== "true";
  THINK_BUSY = true;
  $("btn-think").disabled = true;
  $("think-state").textContent = "…";
  setStatus("op-status", `thinking ${want ? "ON" : "off"} — reloading the model…`, "");
  setPulse("starting", "reloading");
  let body = null, status = 0;
  try {
    ({ body, status } = await api("/api/lab/thinking", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ on: want }),
    }));
  } finally {
    THINK_BUSY = false;                             // always hand the button back (LAB-07)
  }
  if (body && body.ok) {
    $("btn-think").setAttribute("aria-pressed", want ? "true" : "false");
    $("btn-think").classList.toggle("primary", want);
    $("think-state").textContent = want ? "ON" : "off";
    setStatus("op-status", `thinking ${want ? "ON" : "off"}${body.reloaded ? " — model reloaded" : ""}`, "ok");
  } else {
    setStatus("op-status", (body && (body.error || body.detail)) ||
      (status ? `thinking toggle failed (${status})` : "thinking toggle failed (no response)"), "err");
  }
  await refreshStatus();
}

// ---------- chat ----------
function addMsg(role, text) {
  const t = $("transcript");
  const empty = t.querySelector(".empty");
  if (empty) empty.remove();
  const d = document.createElement("div");
  d.className = "msg " + role;
  d.textContent = text;
  t.appendChild(d);
  t.scrollTop = t.scrollHeight;
  return d;
}

function newSession() {
  CHAT_GEN++;                                       // a reply still streaming belongs to the old chat
  SESSION_ID = null;
  MESSAGES = [];
  $("transcript").innerHTML = '<div class="empty">Start a model, then send a message.</div>';
  $("metrics").classList.add("hidden");
  $("thinking").textContent = "";
  window.LabTelemetry?.updateThinkBadge();
  $("session-id").textContent = "no session";
  loadRecents();
}

async function sendMessage(text) {
  if (STREAMING || !text.trim()) return;
  STREAMING = true;
  $("btn-send").disabled = true;
  $("chat-input").disabled = true;

  // Turn ownership (LAB-10): this turn writes into the history it started in, and only while that
  // chat is still the open one. New chat / opening another chat bumps CHAT_GEN.
  const gen = CHAT_GEN;
  const history = MESSAGES;
  const mine = () => gen === CHAT_GEN;
  const userTurn = { role: "user", content: text };
  const dropUserTurn = () => {
    if (history[history.length - 1] === userTurn) history.pop();
  };
  history.push(userTurn);
  addMsg("user", text);
  $("chat-input").value = "";
  const asstEl = addMsg("assistant", "");
  $("thinking").textContent = "";
  window.LabTelemetry?.updateThinkBadge();
  setPulse("starting", "generating");

  const sys = $("sys-text").value;
  const payload = {
    messages: history,
    session_id: SESSION_ID || undefined,
    temperature: parseFloat($("inp-temp").value),
    top_p: parseFloat($("inp-topp").value),
    max_tokens: parseInt($("inp-maxtok").value, 10),
  };
  if (sys.trim()) payload.system_prompt = sys;

  let acc = "";
  try {
    const resp = await fetch("/api/lab/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const sid = resp.headers.get("X-Session-Id");
    if (sid && mine()) { SESSION_ID = sid; $("session-id").textContent = sid; }
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      try { const j = await resp.json(); msg = j.detail || j.error || msg; } catch (_) {}
      asstEl.remove();
      dropUserTurn();                               // unanswered: never re-send it as context
      if (mine()) addMsg("err", msg);
      return;
    }
    await readSSE(resp, (frame) => {
      if (!mine()) return;                          // the operator moved on; the server keeps the log
      if (frame.type === "delta") {
        acc += frame.content;
        asstEl.textContent = acc;
        $("transcript").scrollTop = $("transcript").scrollHeight;
      } else if (frame.type === "thinking") {
        const th = $("thinking");
        th.textContent += frame.content;
        th.scrollTop = th.scrollHeight;
        window.LabTelemetry?.updateThinkBadge();
      } else if (frame.type === "thinking_only") {
        addMsg("note", `Reply was consumed by thinking (${frame.thinking_chars} chars` +
          (frame.hit_max_tokens ? ", hit max_tokens" : "") + "). Raise max tokens or disable thinking.");
      } else if (frame.type === "usage") {
        const mt = $("metrics");
        mt.classList.remove("hidden");
        mt.textContent = `prompt ${frame.prompt_tokens} · completion ${frame.completion_tokens} · ` +
          `ttft ${frame.ttft_ms}ms · total ${frame.total_ms}ms`;
      } else if (frame.type === "error") {
        addMsg("err", frame.message);
      }
    });
    if (acc) history.push({ role: "assistant", content: acc });
    else dropUserTurn();                            // a turn that produced nothing leaves no trace
  } catch (e) {
    if (!acc) asstEl.remove?.();
    if (!acc) dropUserTurn();
    if (mine()) addMsg("err", `chat request failed: ${(e && e.message) || "network error"}`);
  } finally {
    STREAMING = false;
    loadRecents();
    await refreshStatus();
  }
}

async function readSSE(resp, onFrame) {
  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let sep;
    while ((sep = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, sep);
      buf = buf.slice(sep + 2);
      for (const line of chunk.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const txt = line.slice(5).trim();
        if (!txt) continue;
        try { onFrame(JSON.parse(txt)); } catch (_) {}
      }
    }
  }
}

// ---------- presets ----------
async function loadPresets() {
  const { body } = await api("/api/lab/presets");
  const host = $("presets");
  host.innerHTML = "";
  const buckets = (body && body.buckets) || [];
  if (!buckets.length) { host.innerHTML = '<div class="empty">no presets</div>'; return; }
  buckets.forEach((b) => {
    const h = document.createElement("div");
    h.className = "preset-bucket";
    h.textContent = b.name || b.id;
    host.appendChild(h);
    (b.questions || []).forEach((q) => {
      const btn = document.createElement("button");
      btn.className = "btn small preset-item";
      btn.innerHTML = `<span class="pt">${escapeHtml(q.title || q.id)}</span>`;
      btn.title = q.prompt || "";
      btn.addEventListener("click", () => {
        $("chat-input").value = (q.prompt || "").trim();
        $("chat-input").focus();
      });
      host.appendChild(btn);
    });
  });
}

// ---------- recents ----------
async function loadRecents() {
  const { body } = await api("/api/lab/runs");
  const host = $("recents");
  host.innerHTML = "";
  const sessions = (body && body.sessions) || [];
  if ($("recents-count")) $("recents-count").textContent = String(sessions.length);
  if (!sessions.length) { host.innerHTML = '<div class="empty">no chats yet</div>'; return; }
  sessions.slice(0, 25).forEach((s) => {
    const row = document.createElement("div");
    row.className = "recent-item" + (SESSION_ID === s.id ? " active-session" : "");
    const a = document.createElement("a");
    a.href = "#"; a.textContent = s.id;
    a.addEventListener("click", (e) => { e.preventDefault(); replaySession(s.id); });
    const del = document.createElement("button");
    del.className = "recent-del"; del.textContent = "×"; del.title = "delete";
    del.addEventListener("click", async (e) => {
      e.stopPropagation();
      await api("/api/lab/runs/" + encodeURIComponent(s.id), { method: "DELETE" });
      if (SESSION_ID === s.id) newSession(); else loadRecents();
    });
    row.appendChild(a); row.appendChild(del);
    host.appendChild(row);
  });
}

async function replaySession(id) {
  const { ok, body } = await api("/api/lab/runs/" + encodeURIComponent(id));
  if (!ok) { addMsg("err", `could not open chat ${id}`); return; }
  const events = (body && body.events) || [];
  newSession();
  SESSION_ID = id;
  $("session-id").textContent = id;
  MESSAGES = [];
  const t = $("transcript");
  t.innerHTML = "";
  // The LEGACY cumulative format repeats the previous assistant reply inside the next
  // user_message's messages[]; that echo is the turn just pushed. Only that is a duplicate — a
  // later turn with the same text ('continue', 'ok') is a real turn and must stay (LAB-08).
  // A repeat is decided by POSITION, never by text ('ok' twice is two turns): the legacy echo is
  // the conversation's Nth assistant reply, so it is a duplicate only when N replies are already
  // on screen (from an assistant_message row, or an earlier echo). An assistant_message row or a
  // user turn repeats only the turn pushed right before it.
  const isDuplicate = (role, text) => {
    const last = MESSAGES[MESSAGES.length - 1];
    return !!last && last.role === role && last.content === text;
  };
  const assistantCount = () => MESSAGES.filter((m) => m.role === "assistant").length;

  events.forEach((ev) => {
    if (!ev) return;

    // Derive event type from whichever discriminator is present:
    //   NEW slim shape  -> no `event` key; `role` is canonical ("user"|"assistant")
    //   LEGACY shape    -> explicit `event` key ("user_message"|"assistant_message")
    const evType = ev.event || (
      ev.role === "user" ? "user_message" :
      ev.role === "assistant" ? "assistant_message" : null
    );
    if (!evType) return;

    // ---- user message ----
    if (evType === "user_message") {
      // Legacy shape: no `content` key; cumulative messages[] array instead.
      if (!ev.content && Array.isArray(ev.messages)) {
        const msgs = ev.messages;
        const ordered = [];
        const secondLast = msgs[msgs.length - 2];
        const lastUser = msgs[msgs.length - 1];
        if (secondLast && secondLast.role === "assistant") ordered.push(secondLast);
        if (lastUser && lastUser.role === "user") ordered.push(lastUser);
        ordered.forEach((m) => {
          if (m.role === "system") return;
          const text = contentText(m.content);
          const dup = m.role === "assistant"
            ? msgs.slice(0, msgs.length - 1).filter((x) => x.role === "assistant").length <= assistantCount()
            : isDuplicate(m.role, text);
          if (text && !dup) {
            addMsg(m.role, text);
            MESSAGES.push({ role: m.role, content: text });
          }
        });
      } else {
        // Slim shape (or legacy user_message with explicit content).
        const text = contentText(ev.content);
        if (text) {
          addMsg("user", text);
          MESSAGES.push({ role: "user", content: text });
        }
      }
      return;
    }

    // ---- assistant message ----
    if (evType === "assistant_message") {
      const text = contentText(ev.content);
      if (text && !(ev.event && isDuplicate("assistant", text))) {   // dedupe the legacy echo only
        addMsg("assistant", text);
        MESSAGES.push({ role: "assistant", content: text });
      }
      return;
    }
  });
  if (!t.children.length) t.innerHTML = '<div class="empty">(empty session)</div>';
}

function contentText(c) {
  if (typeof c === "string") return c;
  if (Array.isArray(c)) return c.map((p) => (p && p.text) || "").join("");
  return "";
}

// ---------- util ----------
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ---------- wiring ----------
$("model-select").addEventListener("change", () => {
  renderModelMeta();
  renderSpec();
  window.LabTelemetry?.updateTopHeader(currentModel());
  refreshStatus();
});
$("btn-start").addEventListener("click", doStart);
$("btn-stop").addEventListener("click", doStop);
$("btn-switch").addEventListener("click", doSwitch);
$("btn-think").addEventListener("click", doThink);
$("btn-spec-save").addEventListener("click", saveSpec);
$("btn-new").addEventListener("click", newSession);
$("btn-think-clear").addEventListener("click", () => {
  $("thinking").textContent = "";
  window.LabTelemetry?.updateThinkBadge();
});

$("inp-temp").addEventListener("input", (e) => {
  $("lbl-temp").textContent = parseFloat(e.target.value).toFixed(2);
  window.LabTelemetry?.updateTopHeader(currentModel());
});
$("inp-topp").addEventListener("input", (e) => {
  $("lbl-topp").textContent = parseFloat(e.target.value).toFixed(2);
  window.LabTelemetry?.updateTopHeader(currentModel());
});
$("inp-maxtok").addEventListener("input", () => window.LabTelemetry?.updateTopHeader(currentModel()));

$("chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  sendMessage($("chat-input").value);
});
$("chat-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendMessage($("chat-input").value);
  }
});

// Ctrl+N — the shortcut the sidebar button advertises (`.nc-kbd`). ONE document-level handler,
// so the hint cannot claim a shortcut that nothing binds.
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "n") {
    e.preventDefault();
    newSession();
  }
});

// ---------- init ----------
(async function init() {
  // Each step on its own: one failed load (observatory restarting) must not stop the poller
  // that lets the page recover by itself (LAB-07).
  for (const step of [loadModels, refreshStatus, loadPresets, loadRecents]) {
    try { await step(); } catch (e) { console.error("lab init:", e); }
  }
  startPolling();
  // the models list may have failed above: retry it once the backend answers again
  if (!MODELS.length) {
    const retry = setInterval(async () => {
      try { await loadModels(); } catch (_) {}
      if (MODELS.length) clearInterval(retry);
    }, 5000);
  }
})();

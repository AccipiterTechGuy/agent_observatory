/* train/core.js — the Crew Train board's shared ground: the column shape, the board state
 * (STATE, written only through setState), the DOM and toast helpers, the API calls, dates and
 * durations, the train-run id and its history link, and this browser's localStorage.
 * It imports nothing: every other module builds on it, so it is always evaluated first.
 */

// ---- static board shape ---------------------------------------------------
export var COLUMNS = [
  { key: "designing",   icon: "✏️", name: "Designing",   empty: "Paste a spec below to start a card — words only. Fit the crew in ⚙ Loadout next." },
  { key: "loadout",     icon: "⚙️", name: "Loadout",     empty: "Drag a Designing card here to fit its crew — agent · model · reasoning per role." },
  { key: "on_rails",    icon: "🚉", name: "On Rails",    empty: "Seal a Loadout card (✓ Loadout Complete) and drag it here to queue it." },
  { key: "in_progress", icon: "🚂", name: "In Progress", empty: "The rail is clear — nothing has departed yet." },
  { key: "blocked",     icon: "⛔",       name: "Blocked",     empty: "No blockers. Smooth tracks ahead." },
  { key: "shipped",     icon: "✅",       name: "Shipped",     empty: "Nothing shipped yet — the first arrival lands here." },
];
// agent -> two-letter tag for the composition summary (SU cl · CO cl · AU cx)
export var ABBR = { claude: "cl", codex: "cx", opencode: "oc", antigravity: "ag",
             hermes: "hm", grok: "gk", kimi: "km", qwen: "qw" };
export var STATUS_LABEL = { designing: "designing", loadout: "loadout", on_rails: "on rails",
                     in_progress: "in progress", blocked: "blocked", shipped: "shipped" };
// 🎫 TRACK ID — 8 fixed dependency lanes (finalized mid-flight 2026-07-05, up from 5).
// Colours are CSS vars --track-1..8 in train.css and are rendered as CSS DOTS (NOT
// emoji — teal/pink have no circle emoji). The store validates 1..TRACK_MAX / null.
export function trackMax() {
  var m = STATE && STATE.track_max;
  return (typeof m === "number" && m > 0) ? m : 8;
}

// The ?v= cache-buster the board's entry (train.js) was loaded with — reused for the rail-yard
// photos so an art swap busts the cached image exactly like a JS change (runtime/state.py scans
// train_art/).
export var ASSET_V = (function () {
  var s = document.querySelector('script[src*="/static/train.js"]');
  var m = s && /[?&]v=([^&#]+)/.exec(s.src || "");
  return m ? m[1] : "";
})();

export var board = document.getElementById("train-board");
var toastEl = document.getElementById("tc-toast");
export var calibEl = document.getElementById("tc-calib");
export var calibXEl = document.getElementById("tc-calib-x");
export var STATE = { cards: [], board: {}, agent_config: {}, agents: [],
              role_keys: ["SU", "CO", "AU"], optional_role_keys: [], role_defaults: {}, auto: "auto" };
// the one writer of STATE (other modules import it, and an import is read-only)
export function setState(d) { STATE = d; }
var toastTimer = null;

// ---- tiny DOM helper ------------------------------------------------------
export function el(tag, cls, text) {
  var n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}
export function toast(msg, ms) {
  if (!toastEl) return;
  toastEl.textContent = msg;
  toastEl.hidden = false;
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(function () { toastEl.hidden = true; }, ms || 3200);
}
window.trainToast = toast;          // the top bar's ⏹ STOP says what the stop did, too
export function AUTO() { return STATE.auto || "auto"; }

// ---- API (validate + delegate lives server-side; here we just call) -------
export function getState() {
  return fetch("/api/train/state", { cache: "no-store" }).then(function (r) { return r.json(); });
}
// STALE-STATE FENCE (TRAINUI-12): a board state is only as fresh as the moment its request
// STARTED. Every write stamps STATE_FENCE.writeAt as it begins, and the board ignores any state
// whose request started before the newest write or before the state it already shows — so an
// 8 s poll that was in flight during a move can no longer redraw the card in its old place.
export var STATE_FENCE = { writeAt: 0, appliedAt: 0 };
export function stateIsFresh(requestedAt) {
  return requestedAt >= STATE_FENCE.writeAt && requestedAt >= STATE_FENCE.appliedAt;
}
export function post(path, body) {
  STATE_FENCE.writeAt = performance.now();
  return fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  }).then(function (r) {
    return r.json().then(function (d) {
      if (!r.ok || !d.ok) throw new Error((d && d.error) || ("HTTP " + r.status));
      return d;
    });
  });
}
export function fmtDate(iso) {
  if (!iso) return "";
  var d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso).slice(0, 10);
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

// TRAIN-MODULE: 🗄 CREW TRAIN HISTORY (T3a) board tie-in — a shipped/blocked card's
// crew_id IS the train run id (stamped by conveyor_engine.transitions.depart). A
// plain crew_id (crew engine, not the train) never matches this shape, so the link
// only appears for runs the history page can actually resolve.
export var RUN_ID_RE = /^\d{4}-\d{2}-\d{2}_\d{4,}$/;

export function historyLink(card) {
  if (!card.crew_id || !RUN_ID_RE.test(card.crew_id)) return null;
  var a = document.createElement("a");
  a.className = "tc-history-link";
  a.href = "/train_history#" + encodeURIComponent(card.crew_id);
  a.textContent = "history ▸";
  return a;
}

// T3: minimal run-info for an IN PROGRESS card — elapsed since the card's own
// updated_at (bumped by the engine's transitions on every status change, so this reads
// "time since the last engine touch", not just "time since departure"). No pane embeds,
// no video/photo — the heavy 📺 LIVE VIEW is a separate later card.
export function elapsedSince(iso) {
  var t = iso ? Date.parse(iso) : NaN;
  if (isNaN(t)) return "—";
  var s = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (s < 60) return s + "s";
  var m = Math.floor(s / 60);
  if (m < 60) return m + "m";
  var h = Math.floor(m / 60);
  return h + "h " + (m % 60) + "m";
}
export function lsGet(k) { try { return localStorage.getItem(k); } catch (_) { return null; } }
export function lsSet(k, v) { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (_) { /* private window */ } }

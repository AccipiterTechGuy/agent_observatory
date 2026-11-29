/* train/run.js — the run behind a card, read from /api/train/history/<run>: its log parsed into
 * entries, a running card's held / rework state, and why a ⛔ card stopped (a BLOCKER from any
 * role and the supervisor's ruling, an operator ⏹ Stop, a FAIL verdict).
 */

import { RUN_ID_RE, STATE } from "./core.js";
import { repaintBlockBox } from "./card.js";
import { ROLE_TOK } from "./tabs.js";

// ---- the run behind a 🚂 card: /api/train/history/<run> (meta + log text + run.json) ----
var LOG_RE = /^\[([^\]]+)\] (.+?) \(([^)]+)\): (.*)$/;
function parseLog(text) {
  var out = [];
  String(text || "").split("\n").forEach(function (line) {
    var m = line.match(LOG_RE);
    if (m) out.push({ ts: m[1], t: m[1].slice(11, 16), who: m[2], role: m[3], text: m[4] });
    // A continuation line belongs to the entry above it. The log's own "# …" header comes BEFORE
    // the first entry (out is still empty, so it is skipped); a "#" line after that is markdown
    // inside an agent's handoff and must be kept — it used to be dropped.
    else if (out.length && line) out[out.length - 1].text += "\n" + line;
  });
  return out;
}
// A REWORK is the work being sent back to the coder — exactly what the conveyor engine counts:
// any non-PASS gate verdict (NEEDS_FIX, FAIL, QUESTION) routed back to CO, which it logs as
// "… routing back to coder (rework #N)". A BLOCKER — even one the supervisor OVERRULED — is not a
// rework (it used to be counted, and the drawer disagreed with the ⛔ box and with the engine).
var ENGINE_REWORK_RE = /routing back to coder \(rework #\d+\)/;
export function isRework(e) {   // a gate verdict that sends the work back (fallback for old logs)
  return e.role !== "system" && /^DECISION: (NEEDS_FIX|FAIL)/.test(e.text);
}
export function reworkCount(log) {
  var engine = (log || []).filter(function (e) { return e.role === "system" && ENGINE_REWORK_RE.test(e.text); }).length;
  return engine || (log || []).filter(isRework).length;   // logs before the engine wrote the line
}
export function logKind(e) {
  var t = e.text;
  if (/^DECISION: PASS/.test(t)) return "pass";
  if (/^(DECISION: (NEEDS_FIX|FAIL)|BLOCKER)/.test(t)) return "fix";
  if (/^DONE:/.test(t)) return "done";
  if (e.role === "system" && /run held|filed no `DONE:`/.test(t)) return "held";
  if (e.role === "system" && /Stopped by operator/.test(t)) return "stop";
  if (e.role === "supervisor" && /^ADJUDICATION:\s*(REAL|OVERRULED)/.test(t)) return "rule";
  // the run handed its coder step to the SECOND CODER (auditor `switch-coder` / operator)
  if ((e.role === "auditor" || e.role === "operator") && /^CODER SWITCH:/.test(t)) return "switch";
  return e.role === "system" ? "sys" : "note";
}
// A run's state as its own log tells it: HELD (the engine's "filed no DONE: handoff" line, and
// the role has not spoken since) and how many times a gate sent the work back.
export function runState(log) {
  var held = null;
  (log || []).forEach(function (e) {
    var k = logKind(e);
    if (k === "held") held = e;
    else if (held && e.role !== "system") held = null;
  });
  return { held: held, rework: reworkCount(log) };
}
export function fetchRun(card) {
  var rid = card.crew_id;
  if (!rid || !RUN_ID_RE.test(rid)) return Promise.resolve(null);
  return fetch("/api/train/history/" + encodeURIComponent(rid), { cache: "no-store" })
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (d) {
      if (!d || !d.run_json) return null;
      return { id: rid, run: d.run_json, log: parseLog(d.log_text) };
    })
    .catch(function () { return null; });
}
export function fetchPreviousRuns() {
  return fetch("/api/train/history", { cache: "no-store" })
    .then(function (r) { return r.ok ? r.json() : { runs: [] }; })
    .then(function (d) { return d.runs || []; })
    .catch(function () { return []; });
}
// ---- ✅ / ⛔ an ended run, read from its own log ---------------------------------------------
// The ⛔ box on the board reads the run behind the card once — an ended run no longer changes —
// and again only when the engine touches the card, or every 8 s while a BLOCKER still waits on
// the supervisor's ruling. The box is re-painted in place; the board is never re-drawn for it.
var ENDED = {};                   // run id → { at: card.updated_at, R, pending, t, busy }
export function endedRun(card) {
  var id = card.crew_id;
  if (!id || !RUN_ID_RE.test(id)) return null;
  var hit = ENDED[id];
  var stale = !hit || hit.at !== card.updated_at || (hit.pending && Date.now() - hit.t > 8000);
  if (stale && !(hit && hit.busy)) {
    ENDED[id] = { at: card.updated_at, R: hit ? hit.R : null, pending: !!(hit && hit.pending), t: Date.now(), busy: true };
    fetchRun(card).then(function (R) {
      ENDED[id] = { at: card.updated_at, R: R, pending: !!(R && blockCause(card, R).pending), t: Date.now() };
      if (R) repaintBlockBox(card.slug);
    });
  }
  return ENDED[id].R;
}
function fmtSecs(s) {
  if (isNaN(s)) return "";
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + "s";
  var m = Math.floor(s / 60);
  if (m < 60) return m + "m";
  return Math.floor(m / 60) + "h " + (m % 60) + "m";
}
export function durBetween(a, b) { return a && b ? fmtSecs((Date.parse(b) - Date.parse(a)) / 1000) : ""; }
// Why a ⛔ card stopped, as its log tells it — the LAST of:
//   a BLOCKER: from any role (CO, AU or SU), then the supervisor's ADJUDICATION: REAL / OVERRULED
//   (none yet = the run is alive, waiting for the ruling);
//   the operator's ⏹ Stop (no ruling needed); a gate's DECISION: FAIL.
// Nothing in the log → the card's own verdict text, raised by the engine.
export function blockCause(card, R) {
  var log = R ? R.log : [], c = null;
  log.forEach(function (e) {
    var t = e.text, m;
    if (e.role !== "system" && /^BLOCKER:/.test(t)) {
      c = { kind: "blocker", e: e, why: t.replace(/^BLOCKER:\s*/, ""), by: ROLE_TOK[e.role] || e.role };
    } else if (c && c.kind === "blocker" && !c.ruling && e.role === "supervisor"
               && (m = t.match(/^ADJUDICATION:\s*(REAL|OVERRULED)\b\s*—?\s*/))) {
      c.ruling = { kind: m[1], e: e, why: t.slice(m[0].length) };
    } else if (e.role === "system" && /Stopped by operator/.test(t)) {
      c = { kind: "stop", e: e, why: "Stopped by operator", by: "operator" };
    } else if (e.role !== "system" && /^DECISION: FAIL/.test(t)) {
      c = { kind: "fail", e: e, why: t.replace(/^DECISION: FAIL\s*—?\s*/, ""), by: ROLE_TOK[e.role] || e.role };
    }
  });
  if (!c) c = { kind: "other", e: null, by: "engine",
                why: String(card.verdict || "").split("\n")[0].replace(/^DECISION: \w+\s*—\s*/, "") || "No reason was recorded." };
  var run = R ? R.run : {};
  c.pending = c.kind === "blocker" && !c.ruling;
  c.from = run.created_at || null;
  c.at = c.e ? c.e.ts : (run.updated_at || card.updated_at);
  c.rework = reworkCount(log);
  return c;
}
export function raisedText(c) {
  if (c.kind === "blocker") return "raised by " + c.by + " · " + c.e.t;
  if (c.kind === "fail") return "FAIL verdict by " + c.by + " · " + c.e.t;
  if (c.kind === "stop") return "raised by operator (⏹ Stop)";
  return "";
}
export function rulingText(c) {
  if (c.kind === "stop") return "no SU ruling needed";
  if (c.kind !== "blocker") return "";
  if (!c.ruling) return "waiting for SU ruling";
  return "SU ruled " + c.ruling.kind + " · " + c.ruling.e.t + (c.ruling.why ? " — " + c.ruling.why : "");
}
// 🎫 the cards on this card's colour that cannot leave while it stays ⛔
export function frozenBehind(card) {
  if (card.track == null) return [];
  return (STATE.cards || []).filter(function (c) {
    return c !== card && c.track === card.track && (c.status === "on_rails" || c.status === "loadout");
  });
}

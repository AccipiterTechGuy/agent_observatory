/* train/tabs.js — the drawer's Card and Log tabs: 🚉 departure, 🚂 run, ✅ result, ⛔ cause and
 * what now, handoffs & verdicts, panes, crew, the 🎫 chain, previous runs, and the run log with
 * its filters.
 */

import {
  el, elapsedSince, fmtDate, historyLink, post, STATE, STATUS_LABEL, toast
} from "./core.js";
import { agentName, launchBlock, loadoutReadonly, shortRow } from "./loadout.js";
import { statusSlot, stopClearBtn, verdictNote } from "./card.js";
import { refresh } from "./board.js";
import { cardLane, colourLane, laneCount, laneVar, paneName, PREVIEW_LANES } from "./lanes.js";
import { blockCause, durBetween, frozenBehind, isRework, logKind, runState } from "./run.js";
import { hidePop, moveCard, pop, popActions, renderDrawer } from "./drawer.js";

// ---- Card tab sections ------------------------------------------------------------------
function sec(label, isNew) {
  var s = el("div", "ty-pop-sec");
  var h = el("span", "ty-pop-lbl", label);
  s.appendChild(h);
  return s;
}
function kv(rows) {
  var dl = el("dl", "tdr-kv");
  rows.forEach(function (r) {
    if (!r) return;
    dl.appendChild(el("dt", null, r[0]));
    var dd = el("dd");
    if (typeof r[1] === "string") dd.textContent = r[1]; else dd.appendChild(r[1]);
    if (r[2]) dd.className = r[2];
    dl.appendChild(dd);
  });
  return dl;
}
export function clockOf(iso) {
  var d = new Date(iso);
  return isNaN(d) ? "" : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}
function cardLabel(c) {
  var s = (c.short_title || "").trim();
  return s ? s.split(" · ")[0] : c.title;
}
// A compact chip label: the short name, else the title without the word every card of the
// chain starts with ("Parquet 08 archive repair…" → "08 archive repair…"). Full title on hover.
function chipLabel(c, cards) {
  var s = (c.short_title || "").trim();
  if (s) return s;
  var first = function (x) { return String(x.title || "").split(" ")[0]; };
  var t = String(c.title || "");
  if (cards.length > 1 && cards.every(function (x) { return first(x) === first(c); })) t = t.slice(first(c).length).trim();
  return t.length > 22 ? t.slice(0, 21) + "…" : t;
}
// 🚉 why a card on the rails has not left yet — every reason the engine would give.
function departureSec(card, L) {
  var N = laneCount();
  var s = sec("departure");
  var ls = (STATE.lanes_state || []).filter(function (x) { return x.lane === L; })[0] || {};
  var cards = STATE.cards || [];
  var queue = cards.filter(function (c) { return c.status === "on_rails" && cardLane(c, N) === L; });
  var at = queue.indexOf(queue.filter(function (c) { return c.slug === card.slug; })[0]);
  var running = cards.filter(function (c) { return c.status === "in_progress" && cardLane(c, N) === L; })[0];
  var frozen = card.track != null && cards.filter(function (c) {
    return c !== card && c.track === card.track && c.status === "blocked";
  })[0];
  var autofeedOn = window.__trainAutofeedOn;
  // a LANDING (a shipped run whose panes are still up) — not the running train, which the
  // engine also counts as a hold but which is simply "lane busy" here
  var landing = function (h) { return h && h.seconds_left != null ? h : null; };
  var hold = landing(ls.landing_hold) || landing(STATE.landing_hold);
  var lead, tone = "warn";
  if (autofeedOn === false) { lead = "Won't leave: AUTO-FEED is off. Nothing departs until it is armed."; tone = "bad"; }
  else if (STATE.restart_pending) lead = "Held: an observatory restart is queued. Every lane waits for it.";
  else if (frozen) { lead = "Won't leave: 🎫 T" + card.track + " is frozen — " + cardLabel(frozen) + " is ⛔ blocked."; tone = "bad"; }
  else if (at > 0) lead = "#" + (at + 1) + " on lane " + L + ", behind " + cardLabel(queue[at - 1]) + ".";
  else if (running) lead = "Next on lane " + L + " — leaves when " + cardLabel(running) + " finishes.";
  else if (ls.departing) lead = "Next on lane " + L + " — a train is departing there now.";
  else if (hold) lead = "Next on lane " + L + " — waits for run " + (hold.run_id || "?") + " to finish landing.";
  else { lead = "Leaving now: lane " + L + " is free (the engine checks every 5 s)."; tone = "ok"; }
  var leadEl = el("div", "tdr-lead");
  leadEl.appendChild(el("span", "tdr-dot " + tone));
  leadEl.appendChild(document.createTextNode(lead));
  s.appendChild(leadEl);
  var q = el("div", "tdr-queue"), lane = (running ? [running] : []).concat(queue);
  var chip = function (cls, text, c) { var x = el("span", cls, text); x.title = c.title; q.appendChild(x); };
  if (running) chip("tdr-q run", "● " + chipLabel(running, lane), running);
  queue.forEach(function (c, i) {
    chip("tdr-q" + (c.slug === card.slug ? " me" : ""), (i + 1) + " · " + chipLabel(c, lane) + (c.slug === card.slug ? " ← this card" : ""), c);
  });
  var laneTxt = running
    ? "busy — " + cardLabel(running) + " is running" + (running.current_role ? " (" + running.current_role + " step)" : "")
    : ls.departing ? "a train is departing" : "free";
  var holdTxt = hold
    ? "run " + (hold.run_id || "?") + " is landing" + (hold.seconds_left != null ? " (≤" + Math.max(1, Math.ceil(hold.seconds_left / 60)) + " min)" : "")
    : "none";
  s.appendChild(kv([
    ["lane " + L, laneTxt],
    ["queue", q],
    ["auto-feed", autofeedOn === false ? "off — arm it to let cards depart" : autofeedOn ? "on — departs by itself" : "—"],
    ["landing hold", holdTxt],
  ]));
  return s;
}
// 🚂 the run: steps, held/rework state, handoffs + verdicts, panes. ✅ the same, finished: every
// step done, when it shipped and how long it took. ⛔ no step chips — the cause section says
// who raised what, and the crew table what each role filed (a blocker can come from any role).
function runSecs(card, L) {
  var frag = document.createDocumentFragment();
  var R = runOf(card);
  var shipped = card.status === "shipped", blocked = card.status === "blocked";
  var s = sec("run");
  var log = R ? R.log : [];
  var rs = runState(log), held = shipped || blocked ? null : rs.held, rework = rs.rework;
  if (held) {
    var cb = el("div", "tdr-callout");
    cb.appendChild(el("b", null, "⏸ Held — needs you"));
    cb.appendChild(el("span", null, held.t + " · " + held.text.replace(/^[a-z]+: /, "")));
    s.appendChild(cb);
  }
  var ORDER = ["CO", "AU", "SU"], at = shipped ? ORDER.length : ORDER.indexOf(card.current_role);
  var pipe = el("div", "tdr-pipe");
  ORDER.forEach(function (r, i) {
    if (i) pipe.appendChild(el("span", "tdr-arrow", "→"));
    pipe.appendChild(el("span", "tdr-st" + (i === at ? (held ? " held" : " now") : i < at ? " done" : ""), r + (i === at ? (held ? " ⏸" : " ●") : i < at ? " ✓" : "")));
  });
  pipe.appendChild(el("span", rework ? "tdr-rw" : "ty-note",
    rework ? "↺ rework " + rework + " · sent back " + rework + "×" : "no reworks yet"));
  if (!blocked) s.appendChild(pipe);
  var run = R ? R.run : {};
  var since = run.created_at || card.updated_at;
  var link = historyLink(card);
  var landed = run.shipped_at || card.updated_at, cause = blocked ? blockCause(card, R) : null;
  s.appendChild(kv([
    ["run", card.crew_id || "—", "mono"],
    shipped || blocked ? ["departed", since ? fmtDate(since) + " · " + clockOf(since) : "—"]
      : ["departed", (since ? clockOf(since) + " · ⏱ " : "") + elapsedSince(since)],
    shipped ? ["shipped", clockOf(landed) + " · took " + durBetween(since, landed)] : null,
    blocked && cause.at ? ["blocked", clockOf(cause.at) + " · ran " + durBetween(since, cause.at)] : null,
    shipped && card.merge_hash ? ["merge", card.merge_hash, "mono"] : null,
    blocked && rework ? ["reworks", String(rework)] : null,
    run.branch ? ["branch", run.branch, "mono"] : null,
    run.workspace ? ["worktree", run.workspace, "mono"] : null,
    card.verdict && !shipped && !blocked ? ["last verdict", card.verdict] : null,
  ]));
  if (link) s.appendChild(link);
  frag.appendChild(s);
  var turns = log.filter(function (e) {
    var k = logKind(e);
    return k === "stop" || k === "rule" || k === "switch" || (e.role !== "system" && /done|fix|pass/.test(k));
  });
  if (turns.length) {
    var t = sec("handoffs & verdicts");
    var list = el("div", "tdr-passes"), n = 0;
    turns.forEach(function (e) {
      var k = logKind(e);
      if (isRework(e)) n++;   // numbers the send-backs (NEEDS_FIX and FAIL) like the engine's "rework #N"
      var row = el("div", "tdr-pass " + (k === "fix" ? "fix" : k === "stop" || k === "rule" ? "stop" : "ok"));
      row.appendChild(el("span", "t", e.t));
      row.appendChild(el("span", "who r-" + e.role, e.role === "system" ? "eng" : ROLE_TOK[e.role] || e.role));   // 26 px column
      var what = el("span", "what");
      what.appendChild(el("b", null, k === "done" ? "DONE" : k === "pass" ? "PASS" : k === "stop" ? "STOPPED"
        : k === "rule" ? "RULED " + e.text.match(/REAL|OVERRULED/)[0]
        : k === "switch" ? "→ CODER 2"
        : /BLOCKER/.test(e.text) ? "BLOCKER" : /^DECISION: FAIL/.test(e.text) ? "FAIL #" + n : "NEEDS_FIX #" + n));
      what.appendChild(document.createTextNode(" " + e.text.replace(/^DONE:\s*|^DECISION: (PASS|NEEDS_FIX|FAIL)\s*—\s*|^BLOCKER:\s*|^ADJUDICATION:\s*\w+\s*—?\s*|^CODER SWITCH:\s*/, "")));
      what.title = e.text;
      row.appendChild(what);
      list.appendChild(row);
    });
    t.appendChild(list);
    frag.appendChild(t);
  }
  if (blocked) return frag;
  var p = sec("panes");
  var panes = run.panes || {}, closed = run.panes_closed || {};
  // a run that switched coder also has coder 2's pane (CO2), listed right after coder 1's
  var SEATS = panes.CO2 ? ["CO", "CO2", "AU", "SU"] : ORDER;
  p.appendChild(kv(SEATS.map(function (r) {
    var sid = panes[r];
    var st = el("span");
    st.appendChild(el("span", "tdr-dot " + (sid && !closed[r] ? "ok" : "off")));
    st.appendChild(document.createTextNode(sid ? (closed[r] ? "closed " + clockOf(closed[r]) : "open · " + sid) : "not started yet"));
    return [paneName(run.lane || L, r), st];
  })));
  if (!shipped) {
    var open = el("a", "tdr-link", "Open the Terminal page ▸");
    open.href = "/live_pty";
    p.appendChild(open);
  }
  frag.appendChild(p);
  return frag;
}
// 🎫 the card's chain: same colour, departs in order, one at a time.
function chainSec(card) {
  if (card.track == null) return null;
  var N = laneCount();
  var same = (STATE.cards || []).filter(function (c) { return c.track === card.track; });
  var byOrder = function (a, b) { return (a.order || 0) - (b.order || 0); };
  var shipped = same.filter(function (c) { return c.status === "shipped"; }).sort(byOrder);
  var live = same.filter(function (c) { return c.status === "in_progress"; });
  var rails = same.filter(function (c) { return c.status === "on_rails"; });
  var blocked = same.filter(function (c) { return c.status === "blocked"; });
  var later = same.filter(function (c) { return c.status === "loadout" || c.status === "designing"; });
  var s = sec("🎫 T" + card.track + " chain");
  var ch = el("div", "tdr-chain");
  var add = function (c, cls, mark) {
    var x = el("span", cls + (c.slug === card.slug ? " me" : ""), chipLabel(c, same) + (mark || ""));
    x.title = c.title + " — " + (STATUS_LABEL[c.status] || c.status);
    ch.appendChild(x);
  };
  var sh = splitShipped(shipped);
  if (sh.hidden) ch.appendChild(el("span", "ship", "+" + sh.hidden + " shipped"));
  sh.shown.forEach(function (c) { add(c, "ship", " ✓"); });
  blocked.forEach(function (c) { add(c, "blk", " ⛔"); });
  live.forEach(function (c) { add(c, "runc", " ●"); });
  rails.forEach(function (c) { add(c, "rail"); });
  later.forEach(function (c) { add(c, "later"); });
  s.appendChild(ch);
  var rides = colourLane(card, N);
  s.appendChild(el("span", "ty-note", "Cards on one 🎫 colour leave in order, one at a time"
    + (rides ? ", on lane " + rides + "." : ".")));
  return s;
}
// The chain shows the newest SHIPPED_SHOWN shipped cards and a "+N shipped" marker for the rest.
// Pure (no DOM) so it can be tested. The marker used to need > 4 while only 3 were drawn, so with
// exactly 4 the oldest card vanished with no marker.
var SHIPPED_SHOWN = 3;
function splitShipped(shipped) {
  var shown = shipped.slice(-SHIPPED_SHOWN);
  return { shown: shown, hidden: shipped.length - shown.length };
}
function previousRunsSec(card) {
  var s = sec("previous runs");
  if (pop.runs == null) { s.appendChild(el("span", "ty-note", "Loading…")); return s; }
  var mine = pop.runs.filter(function (r) { return r.card_slug === card.slug && r.run_id !== card.crew_id; });
  if (!mine.length) { s.appendChild(el("span", "ty-note", "None — this card has not run before.")); return s; }
  var list = el("div", "tdr-runs");
  mine.forEach(function (r) {
    var a = el("a", "tdr-run");
    a.href = "/train_history#" + encodeURIComponent(r.run_id);
    a.appendChild(el("span", "mono", r.run_id));
    var vt = r.verdict_tail && typeof r.verdict_tail === "object" ? r.verdict_tail.text : r.verdict_tail;
    a.appendChild(el("span", "ty-note", (r.status || "?") + (vt ? " · " + String(vt).slice(0, 80) : "")));
    list.appendChild(a);
  });
  s.appendChild(list);
  return s;
}

// ---- ✅ / ⛔ drawer sections ------------------------------------------------------------------
function runOf(card) { return pop.run && pop.run.id === card.crew_id ? pop.run : null; }
// ✅ the result first: the merge, and the supervisor's own last word on it
function resultSec(card) {
  var s = sec("result");
  var R = runOf(card), last = null;
  (R ? R.log : []).forEach(function (e) { if (e.role === "supervisor" && logKind(e) === "pass") last = e; });
  var cb = el("div", "tdr-callout ok");
  cb.appendChild(el("b", null, "✓ Shipped" + (card.merge_hash ? " — merged " + card.merge_hash : "")));
  var said = last ? "SU: " + last.text.replace(/^DECISION: PASS\s*—\s*(DECISION: PASS\s*—\s*)?/, "")
                  : String(card.verdict || "").replace(/^DECISION: PASS\s*—\s*(DECISION: PASS\s*—\s*)?/, "");
  if (said) cb.appendChild(el("span", "clamp", said));
  s.appendChild(cb);
  return s;
}
// ⛔ the cause: what stopped it, who raised it, the supervisor's ruling, the run's state now
function causeSec(card) {
  var s = sec("cause");
  var R = runOf(card), c = blockCause(card, R), run = R ? R.run : {};
  var cb = el("div", "tdr-callout bad");
  // a blocker can run to pages: its first sentence heads the box, the whole text sits below it
  var first = c.kind === "stop" ? "⏹ Stopped by operator" : c.why.split(/(?<=[.!?])\s/)[0];
  if (first.length > 160) first = first.slice(0, 159) + "…";
  cb.appendChild(el("b", null, first + (c.at ? " — " + fmtDate(c.at) + ", " + clockOf(c.at) : "")));
  var after = c.from && c.at ? durBetween(c.from, c.at) + " after departure" : "";
  var story = {
    stop: "The operator pressed ⏹ Stop" + (after ? " " + after : "") + ". No role raised a blocker, so there was nothing for the supervisor to rule on.",
    blocker: c.by + " raised a blocker" + (after ? " " + after : "") + ". "
      + (!c.ruling ? "The supervisor has not ruled yet — the run waits for it."
         : c.ruling.kind === "REAL" ? "The supervisor ruled it REAL, which ended the run."
         : "The supervisor OVERRULED it."),
    fail: c.by + " gave a FAIL verdict" + (after ? " " + after : "") + ".",
    other: R ? "The log names no blocker or stop; this is the card's own verdict."
       : pop.noRun === card.slug ? "No run record could be read for this card (it stopped before a run started, or the run's files are gone) — this is the card's own verdict."
       : "Reading the run…",
  }[c.kind];
  cb.appendChild(el("span", null, story));
  s.appendChild(cb);
  var full = [c.kind !== "stop" && c.why !== first ? [c.kind === "fail" ? "FAIL verdict" : c.kind === "blocker" ? "the blocker" : "the verdict", c.why] : null,
              c.ruling && c.ruling.why ? ["SU's ruling", c.ruling.why] : null].filter(Boolean);
  full.forEach(function (f) {
    var box = el("div", "tdr-said");
    box.appendChild(el("span", "ty-pop-lbl", f[0]));
    var body = el("div", "clamp", f[1]);
    box.appendChild(body);
    if (f[1].length > 280) {
      var more = el("button", "tdr-more", "show all");
      more.type = "button";
      more.addEventListener("click", function () {
        box.classList.toggle("open");
        more.textContent = box.classList.contains("open") ? "show less" : "show all";
      });
      box.appendChild(more);
    }
    s.appendChild(box);
  });
  var panes = run.panes || {}, closed = run.panes_closed || {};
  var open = Object.keys(panes).filter(function (r) { return !closed[r]; }).length;
  var lastE = R && R.log.length ? R.log[R.log.length - 1] : null;
  s.appendChild(kv([
    ["raised by", c.kind === "blocker" || c.kind === "fail" ? c.by : c.kind === "stop" ? "operator (⏹ Stop)" : "engine"],
    c.kind === "stop" || c.kind === "blocker" ? ["SU ruling", c.kind === "stop" ? "none needed (operator stop)"
      : c.ruling ? c.ruling.kind + " · " + c.ruling.e.t : "waiting — the run is paused for it", c.pending ? "warn" : ""] : null,
    lastE ? ["last entry", (lastE.role === "system" ? "engine" : lastE.who) + " · " + lastE.t + " · “" + lastE.text.split("\n")[0].slice(0, 90) + "”"] : null,
    R ? ["run state", (c.pending ? "alive — waiting for the ruling" : "ended") + " · "
         + (open ? open + " pane" + (open === 1 ? "" : "s") + " not recorded closed" : "panes closed")] : null,
  ]));
  return s;
}
// ⛔ what now — the ways out, and what this card holds up
function whatNowSec(card) {
  var s = sec("what now");
  var wait = frozenBehind(card);
  s.appendChild(kv([
    ["re-run it", "◀ Loadout, fix the spec or crew, seal, then rail it again"],
    stopClearBtn(card) ? ["tidy up", "⏹ Stop & clear closes its panes and releases the lane lock"] : null,
    wait.length ? ["held up", "🎫 T" + card.track + " is frozen: " + wait.map(cardLabel).join(", ") + " can't depart until this card moves", "bad"] : null,
  ]));
  var row = el("div", "ty-acts");
  var back = el("button", null, "◀ Loadout (re-run)");
  back.type = "button";
  back.addEventListener("click", function () { hidePop(false); moveCard(card, { status: "loadout" }); });
  row.appendChild(back);
  var clr = stopClearBtn(card);
  if (clr) row.appendChild(clr);
  var del = el("button", "ty-del", "× Delete");
  del.type = "button";
  del.addEventListener("click", function () {
    if (!window.confirm("Delete card “" + card.title + "”?")) return;
    hidePop(false);
    post("/api/train/card/" + card.slug + "/delete", {})
      .then(refresh).catch(function (e) { toast("Delete failed: " + e.message); });
  });
  row.appendChild(del);
  s.appendChild(row);
  return s;
}
// ⛔ the crew, once: each role's model, what it last filed, and its pane
var ROLE_OF = { CO: "coder", CO2: "coder2", AU: "auditor", SU: "supervisor" };
function crewTableSec(card, L) {
  var s = sec("crew");
  var R = runOf(card), run = R ? R.run : {}, log = R ? R.log : [];
  var panes = run.panes || {}, closed = run.panes_closed || {};
  var c = blockCause(card, R);
  if (card.repo_path) {
    var repo = el("div", "tc-lo-ro-repo");
    repo.appendChild(el("span", "ic", "📁"));
    repo.appendChild(el("span", "p", card.repo_path));
    s.appendChild(repo);
  }
  var grid = el("div", "tdr-crew");
  // the optional second coder (CO2) gets its own row — only when the card sets one
  ((card.loadout || {}).CO2 ? ["CO", "CO2", "AU", "SU"] : ["CO", "AU", "SU"]).forEach(function (r) {
    var lo = (card.loadout || {})[r] || {};
    var mine = log.filter(function (e) { return e.role === ROLE_OF[r] && /done|fix|pass|rule/.test(logKind(e)); });
    var last = mine[mine.length - 1];
    var step;
    if (c.kind === "blocker" && c.by === r && last === c.e) step = ["x", "raised the blocker"];
    else if (last) {
      var k = logKind(last);
      step = k === "rule" ? ["x", "ruled " + last.text.match(/REAL|OVERRULED/)[0]]
        : k === "done" ? ["ok", "✓ done"] : k === "pass" ? ["ok", "✓ pass"]
        : /^DECISION: FAIL/.test(last.text) ? ["x", "✗ fail"] : /^BLOCKER/.test(last.text) ? ["x", "raised a blocker"] : ["warn", "↺ needs fix"];
    } else step = panes[r] ? ["no", "no handoff"] : ["no", "not reached"];
    grid.appendChild(el("span", "r", r));
    var who = el("span", "a");
    who.appendChild(agentName(lo.agent || "?"));
    who.appendChild(el("span", "mm", " " + [lo.model, lo.effort].filter(Boolean).join(" ")));
    grid.appendChild(who);
    grid.appendChild(el("span", "st " + step[0], step[1]));
    grid.appendChild(el("span", "p", panes[r] ? (closed[r] ? "pane closed " + clockOf(closed[r]) : "pane " + panes[r]) : "—"));
  });
  s.appendChild(grid);
  s.appendChild(launchBlock(card));
  var open = el("a", "tdr-link", "Open the Terminal page ▸");
  open.href = "/live_pty";
  s.appendChild(open);
  return s;
}
// ✅ the crew as it departed (the approved shipped drawer)
function crewSec(card) {
  var s = sec("crew");
  s.appendChild(loadoutReadonly(card));
  s.appendChild(launchBlock(card));
  return s;
}
function verdictSec(card) {
  var s = sec("verdict note");
  s.appendChild(verdictNote(card));
  return s;
}
export function cardTab(card, L) {
  var N = laneCount();
  var frag = document.createDocumentFragment();
  // ✅ result · run · handoffs · panes · crew  ⛔ cause · what now · run · handoffs · note · crew
  if (card.status === "shipped" || card.status === "blocked") {
    if (card.status === "shipped") {
      frag.appendChild(resultSec(card));
      frag.appendChild(runSecs(card, L));
      frag.appendChild(crewSec(card));
    } else {
      frag.appendChild(causeSec(card));
      frag.appendChild(whatNowSec(card));
      frag.appendChild(runSecs(card, L));
      frag.appendChild(verdictSec(card));
      frag.appendChild(crewTableSec(card, L));
    }
    var ech = chainSec(card);
    if (ech) frag.appendChild(ech);
    frag.appendChild(previousRunsSec(card));
    if (card.status === "shipped") frag.appendChild(popActions(card, L));
    return frag;
  }
  if (card.status === "on_rails") frag.appendChild(departureSec(card, L));
  if (card.status === "in_progress") frag.appendChild(runSecs(card, L));
  if (card.status !== "in_progress") frag.appendChild(statusSlot(card));
  var sn = shortRow(card);
  if (sn) frag.appendChild(sn);
  frag.appendChild(loadoutReadonly(card));
  frag.appendChild(launchBlock(card));
  if (card.status === "on_rails" && N > 1 && !PREVIEW_LANES) {
    var ms = el("div", "ty-pop-sec");
    ms.appendChild(el("span", "ty-pop-lbl", "lane"));
    var fixed = colourLane(card, N);
    var mv = el("div", "ty-mover");
    for (var n = 1; n <= N; n++) {
      (function (n) {
        var b = el("button");
        b.type = "button";
        b.style.setProperty("--lane", laneVar(n));
        b.setAttribute("aria-pressed", String(n === L));
        b.disabled = !!fixed && n !== fixed;
        b.appendChild(el("i"));
        b.appendChild(document.createTextNode("Lane " + n));
        b.addEventListener("click", function () {
          if (n !== L) moveCard(card, { status: "on_rails", lane: n });
        });
        mv.appendChild(b);
      })(n);
    }
    ms.appendChild(mv);
    if (fixed) ms.appendChild(el("span", "ty-note", "🎫 T" + card.track + " rides Lane " + fixed + ". Same colour, same lane."));
    frag.appendChild(ms);
  }
  var ch = chainSec(card);
  if (ch) frag.appendChild(ch);
  frag.appendChild(previousRunsSec(card));
  frag.appendChild(popActions(card, L));
  return frag;
}

// ---- Log tab (🚂 only): the run's log, newest last, live ------------------------------------
export var ROLE_TOK = { coder: "CO", coder2: "CO2", auditor: "AU", supervisor: "SU", system: "engine" };
export function logTab(card) {
  var box = el("div");
  var R = pop.run && pop.run.id === card.crew_id ? pop.run : null;
  if (!R) { box.appendChild(el("div", "tdr-empty", "Loading the run log…")); return box; }
  var bar = el("div", "tdr-bar");
  var filters = [["all", "All " + R.log.length], ["key", "Handoffs & verdicts"], ["coder", "Coder"]];
  // the second coder's own filter — only when the card sets one, or its log already has coder2 lines
  if ((card.loadout || {}).CO2 || R.log.some(function (e) { return e.role === "coder2"; }))
    filters.push(["coder2", "Coder 2"]);
  filters.concat([["auditor", "Auditor"], ["supervisor", "Supervisor"], ["system", "Engine"]]).forEach(function (f) {
    var b = el("button", "tdr-tiny", f[1]);
    b.type = "button";
    b.setAttribute("aria-pressed", String(pop.filter === f[0]));
    b.addEventListener("click", function () { pop.filter = f[0]; renderDrawer(); });
    bar.appendChild(b);
  });
  var lastE = R.log[R.log.length - 1];
  bar.appendChild(card.status === "in_progress" ? el("span", "tdr-live", "● live — re-read every 8 s")
    : el("span", "tdr-live ended", "■ ended" + (lastE ? " " + clockOf(lastE.ts) : "") + " — full log"));
  box.appendChild(bar);
  var list = el("div", "tdr-log");
  R.log.forEach(function (e) {
    var k = logKind(e);
    if (pop.filter === "key" && !/done|fix|pass|held|stop|rule|switch/.test(k)) return;
    if (/^(coder|coder2|auditor|supervisor|system)$/.test(pop.filter) && e.role !== pop.filter) return;
    var row = el("div", "tdr-ent k-" + k);
    row.appendChild(el("span", "t", e.t));
    row.appendChild(el("span", "who r-" + e.role, e.role === "system" ? "engine" : e.who));
    var tx = el("span", "tx");
    var lab = { done: "DONE", pass: "PASS", held: "HELD", stop: "STOPPED", rule: "RULING", switch: "SWITCH",
                fix: /BLOCKER/.test(e.text) ? "BLOCKER" : /^DECISION: FAIL/.test(e.text) ? "FAIL" : "NEEDS_FIX" }[k];
    var body = el("span", "clamp");
    if (lab) body.appendChild(el("span", "lab", lab));
    body.appendChild(document.createTextNode(e.text.replace(/^DONE:\s*|^DECISION: (PASS|NEEDS_FIX|FAIL)\s*—\s*/, "")));
    tx.appendChild(body);
    if (e.text.length > 280) {
      var more = el("button", "tdr-more", "show all");
      more.type = "button";
      more.addEventListener("click", function () {
        row.classList.toggle("open");
        more.textContent = row.classList.contains("open") ? "show less" : "show all";
      });
      tx.appendChild(more);
    }
    row.appendChild(tx);
    list.appendChild(row);
  });
  box.appendChild(list);
  var link = historyLink(card);
  if (link) box.appendChild(link);
  return box;
}

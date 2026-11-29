/* train/drawer.js — the card drawer: open / close / re-draw (it follows the board's live
 * refresh), its tabs, the resize grip and ⤢ whole-page width, the 8 s run poll, and the
 * Card · Spec · Log strip on the lane cards with its badges.
 */

import {
  board, el, fmtDate, lsGet, lsSet, post, RUN_ID_RE, STATE, STATUS_LABEL, toast
} from "./core.js";
import { compSummary } from "./loadout.js";
import { refresh } from "./board.js";
import { cardLane, laneCount, laneVar, savedLaneCount } from "./lanes.js";
import { blockCause, fetchPreviousRuns, fetchRun, runState } from "./run.js";
import { cardTab, logTab } from "./tabs.js";
import { autosaveOn, designDrawer, saveSpec, SPEC, specTab } from "./spec.js";

// ---- ⓘ CARD DRAWER: the whole card, opened from the tag in a card's corner (or the card) ----
// A drawer on the right: the board stays in view beside it. Three tabs —
//   Card  what the card is and where it stands: why it hasn't left (🚉), its run, steps,
//         handoffs/verdicts + reworks and panes (🚂), crew, launch sequence, lane, its 🎫 chain,
//         previous runs, and the moves/stop that apply;
//   Spec  the card's spec, read-only (the card is sealed — pull it back to Loadout to edit);
//   Log   🚂 only: the run's log, live (re-read every 8 s while the drawer is open).
// The drawer follows the board: when the engine moves the card (departs, ships, blocks) it
// re-draws from the new state. Esc, ✕ or a click on the board's shade closes it.
// AWAITED POLL TIMER (capacity card 2): the open drawer's run poll waits for its own fetch before
// scheduling the next one — an 8 s setInterval kept firing while a slow answer was still out.
function awaitedEvery(fn, delay, immediate) {
  var handle = null, stopped = false;
  function tick() {
    handle = null;
    if (stopped) return;
    var done = function () { if (!stopped) handle = setTimeout(tick, delay); };
    var p;
    try { p = fn(); } catch (e) { p = null; }
    Promise.resolve(p).then(done, done);
  }
  if (immediate) tick(); else handle = setTimeout(tick, delay);
  return { stop: function () { stopped = true; if (handle) clearTimeout(handle); handle = null; } };
}
function stopPollTimer() { if (pop.timer) pop.timer.stop(); pop.timer = null; }

export var pop = { slug: null, tab: "card", tag: null, run: null, runs: null, timer: null,
            filter: "all", scroll: {}, mode: "read", noRun: null };
export var popEl = el("aside", "tdr");
popEl.hidden = true;
popEl.setAttribute("role", "dialog");
popEl.setAttribute("aria-labelledby", "tdr-title");
var shadeEl = el("div", "tdr-shade");
shadeEl.hidden = true;
shadeEl.addEventListener("click", function () { hidePop(false); });
document.body.appendChild(shadeEl);
document.body.appendChild(popEl);
// ↔ The drawer's inner edge is a handle: drag it to make the drawer wider (a long spec, a long
// log). The width is remembered in this browser, per side; double-click resets it.
var gripEl = el("div", "tdr-grip");
gripEl.setAttribute("role", "separator");
gripEl.setAttribute("aria-orientation", "vertical");
gripEl.setAttribute("aria-label", "Drag to resize the drawer (double-click resets)");
gripEl.tabIndex = 0;
function drawerSide() { return popEl.classList.contains("left") ? "left" : "right"; }
// w: pixels, "full" (the whole page — a drag to the screen's edge snaps to it), or null (default)
function setDrawerW(w, save) {
  var vw = document.documentElement.clientWidth;
  if (typeof w === "number" && w >= vw - 24) w = "full";
  if (w == null) popEl.style.removeProperty("--tdr-w");
  else popEl.style.setProperty("--tdr-w", w === "full" ? "100vw" : Math.round(Math.min(Math.max(w, 420), vw)) + "px");
  popEl.classList.toggle("full", w === "full");
  if (save) lsSet("train.drawerW." + drawerSide(), w == null ? null : w === "full" ? "full" : String(parseInt(popEl.style.getPropertyValue("--tdr-w"), 10)));
}
function applyDrawerW() {
  var v = lsGet("train.drawerW." + drawerSide()), w = parseInt(v || "", 10);
  setDrawerW(v === "full" ? "full" : isNaN(w) ? null : w, false);
}
// ⤢ the whole page and back (to the width you had dragged it to)
export function fullBtn() {
  var b = el("button", "ty-pop-x tdr-full", popEl.classList.contains("full") ? "⤡" : "⤢");
  b.type = "button";
  b.title = popEl.classList.contains("full") ? "Back to your width" : "Use the whole page";
  b.setAttribute("aria-label", b.title);
  b.addEventListener("click", function () {
    if (popEl.classList.contains("full")) {
      var prev = parseInt(lsGet("train.drawerW.prev." + drawerSide()) || "", 10);
      setDrawerW(isNaN(prev) ? null : prev, true);
    } else {
      lsSet("train.drawerW.prev." + drawerSide(), String(Math.round(popEl.getBoundingClientRect().width)));
      setDrawerW("full", true);
    }
    b.textContent = popEl.classList.contains("full") ? "⤡" : "⤢";
    b.title = popEl.classList.contains("full") ? "Back to your width" : "Use the whole page";
  });
  return b;
}
// Mid-drag the drawer is never re-drawn (busyHands + renderDrawer wait): a re-draw re-attaches the
// grip, which drops its pointer capture and snapped the width back to the saved one. A re-draw
// asked for meanwhile runs when the drag ends — and ANY end (release, cancel, lost capture) ends it.
function resizing() { return document.body.classList.contains("tdr-resizing"); }
var ENDS = ["pointerup", "pointercancel", "lostpointercapture"];
gripEl.addEventListener("pointerdown", function (e) {
  if (e.button !== 0) return;
  e.preventDefault();
  gripEl.setPointerCapture(e.pointerId);
  document.body.classList.add("tdr-resizing");
  var move = function (ev) {
    setDrawerW(drawerSide() === "left" ? ev.clientX : document.documentElement.clientWidth - ev.clientX, false);
  };
  var end = function () {
    if (!resizing()) return;
    gripEl.removeEventListener("pointermove", move);
    ENDS.forEach(function (k) { gripEl.removeEventListener(k, end); });
    document.body.classList.remove("tdr-resizing");
    setDrawerW(popEl.getBoundingClientRect().width, true);
    if (pop.redraw) { pop.redraw = false; renderDrawer(); }
  };
  gripEl.addEventListener("pointermove", move);
  ENDS.forEach(function (k) { gripEl.addEventListener(k, end); });
});
gripEl.addEventListener("dblclick", function () { setDrawerW(null, true); });
gripEl.addEventListener("keydown", function (e) {
  if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
  e.preventDefault();
  var grow = (e.key === "ArrowRight") === (drawerSide() === "left");
  setDrawerW(popEl.getBoundingClientRect().width + (grow ? 40 : -40), true);
});

export function moveCard(card, body, label) {
  return post("/api/train/card/" + card.slug + "/move", body)
    .then(function (d) { if (d && d.note) toast(d.note); refresh(); })
    .catch(function (e) { toast((label || "Move failed: ") + e.message); });
}
export function popActions(card, L) {
  var sec = el("div", "ty-pop-sec");
  if (card.status === "in_progress") {
    sec.appendChild(el("span", "ty-note", "🚂 Engine-owned. Stop the train to move it."));
    var acts = el("div", "ty-acts");
    var many = savedLaneCount() > 1;
    var stop = el("button", "ty-stop", "⏹ Stop this train" + (many ? " (lane " + L + ")" : ""));
    stop.type = "button";
    stop.addEventListener("click", function () {
      // 🛤 POST {lane} stops ONLY this lane's run; AUTO-FEED is disarmed board-wide all the same.
      var msg = many
        ? "Stop lane " + L + "'s train only? The other lanes keep running. Its agents are told to stop, "
          + "the card goes ⛔ Blocked (movable), and AUTO-FEED is disarmed for every lane — no new "
          + "departure on any lane until you re-arm it."
        : "Stop the train? The engine halts, the agents are told to stop, the card becomes movable, and AUTO-FEED is disarmed (no card departs until you re-arm it).";
      if (!window.confirm(msg)) return;
      hidePop(false);
      post("/api/train/stop", { lane: L })
        .then(function (d) { if (d && d.note) toast("⏹ " + d.note, 8000); refresh(); })
        .catch(function (e) { toast("Stop failed: " + e.message); refresh(); });
    });
    acts.appendChild(stop);
    sec.appendChild(acts);
    return sec;
  }
  var row = el("div", "ty-acts");
  [["◀ Loadout", "loadout"], ["Blocked ▶", "blocked"]].forEach(function (a) {
    var b = el("button", null, a[0]);
    b.type = "button";
    b.addEventListener("click", function () { hidePop(false); moveCard(card, { status: a[1] }); });
    row.appendChild(b);
  });
  var del = el("button", "ty-del", "× Delete");
  del.type = "button";
  del.addEventListener("click", function () {
    if (!window.confirm("Delete card “" + card.title + "”?")) return;
    hidePop(false);
    post("/api/train/card/" + card.slug + "/delete", {})
      .then(refresh).catch(function (e) { toast("Delete failed: " + e.message); });
  });
  row.appendChild(del);
  sec.appendChild(row);
  return sec;
}

// ---- the drawer itself ---------------------------------------------------------------------
function drawerCard() {
  return (STATE.cards || []).filter(function (c) { return c.slug === pop.slug; })[0] || null;
}
export function renderDrawer() {
  if (!pop.slug) return;
  var card = drawerCard();
  if (!card) { hidePop(false); return; }            // deleted under us
  var a = document.activeElement;
  if (a && popEl.contains(a) && /^(INPUT|TEXTAREA)$/.test(a.tagName)) return;   // mid-edit: keep it
  if (resizing()) { pop.redraw = true; return; }      // mid-drag of the grip: re-drawn when it ends
  var N = laneCount(), L = cardLane(card, N);
  if (!hasLog(card) && pop.tab === "log") pop.tab = "card";
  var body0 = popEl.querySelector(".tdr-body");
  if (body0) pop.scroll[pop.tab] = body0.scrollTop;
  popEl.style.setProperty("--lane", laneVar(L));
  popEl.replaceChildren();
  // ✏️ DESIGNING is the board's first column, so its drawer slides in from the LEFT
  popEl.classList.toggle("left", card.status === "designing");
  popEl.appendChild(gripEl);
  applyDrawerW();
  if (card.status === "designing") { designDrawer(card); return; }
  var head = el("div", "tdr-head");
  var row = el("div", "ty-pop-head");
  row.appendChild(el("span", "tc-chip st-" + card.status, STATUS_LABEL[card.status] || card.status));
  if (N > 1 && (card.status === "on_rails" || card.status === "in_progress")) row.appendChild(el("span", "tc-chip ty-lane-chip", "Lane " + L));
  var x = el("button", "ty-pop-x", "×");
  x.type = "button";
  x.setAttribute("aria-label", "close the card");
  x.title = "Close (Esc)";
  x.addEventListener("click", function () { hidePop(true); });
  row.appendChild(fullBtn());
  row.appendChild(x);
  head.appendChild(row);
  var t = el("div", "tdr-title", card.title);
  t.id = "tdr-title";
  head.appendChild(t);
  var chips = el("div", "tc-chips");
  if (card.track) chips.appendChild(el("span", "tc-chip tc-tchip tc-tchip-" + card.track, "🎫 T" + card.track));
  if (card.status !== "blocked") chips.appendChild(el("span", "tc-comp", compSummary(card.roles)));
  if (card.created_at) chips.appendChild(el("span", "tc-date", fmtDate(card.created_at)));
  head.appendChild(chips);
  var tabs = el("div", "tdr-tabs");
  tabs.setAttribute("role", "tablist");
  var list = [["card", "Card", ""], ["spec", "Spec", card.spec ? (card.spec.length / 1000).toFixed(1) + "k" : ""]];
  if (hasLog(card)) list.push(["log", "Log", pop.run && pop.run.id === card.crew_id ? String(pop.run.log.length) : ""]);
  list.forEach(function (tb) {
    var b = el("button");
    b.type = "button";
    b.setAttribute("role", "tab");
    b.setAttribute("aria-selected", String(pop.tab === tb[0]));
    b.appendChild(document.createTextNode(tb[1]));
    if (tb[2]) b.appendChild(el("span", "c", tb[2]));
    b.addEventListener("click", function () { pop.tab = tb[0]; renderDrawer(); });
    tabs.appendChild(b);
  });
  head.appendChild(tabs);
  popEl.appendChild(head);
  var body = el("div", "tdr-body");
  body.setAttribute("role", "tabpanel");
  body.appendChild(pop.tab === "spec" ? specTab(card) : pop.tab === "log" ? logTab(card) : cardTab(card, L));
  popEl.appendChild(body);
  body.scrollTop = pop.scroll[pop.tab] || 0;
}
// The Log tab: 🚂 running, ✅ shipped and ⛔ blocked cards — any card with a train run behind it.
function hasLog(card) {
  return /^(in_progress|shipped|blocked)$/.test(card.status) && !!card.crew_id && RUN_ID_RE.test(card.crew_id);
}
// 🚂 a running card's run + log are re-read every 8 s while its drawer is open; an ended run
// (✅ / ⛔) is read once — again only while a ⛔ BLOCKER still waits on the supervisor's ruling.
// A ⛔ card whose run cannot be read (no run id — e.g. orphaned before departing — or the run's
// record is gone) is remembered, so its cause box says so instead of "Reading the run…" forever.
function markNoRun(card) {
  if (card.status !== "blocked" || pop.noRun === card.slug) return;
  pop.noRun = card.slug;
  renderDrawer();
}
function pollRun() {
  var card = drawerCard();
  if (!card) return;
  if (!hasLog(card)) { markNoRun(card); return; }
  if (card.status !== "in_progress" && pop.run && pop.run.id === card.crew_id
      && !(card.status === "blocked" && blockCause(card, pop.run).pending)) return;
  return fetchRun(card).then(function (R) {
    if (pop.slug !== card.slug) return;
    if (!R) { markNoRun(card); return; }
    if (pop.noRun === card.slug) pop.noRun = null;
    var changed = !pop.run || pop.run.id !== R.id || pop.run.log.length !== R.log.length
      || JSON.stringify(pop.run.run.panes_closed || {}) !== JSON.stringify(R.run.panes_closed || {});
    pop.run = R;
    noteRun(card, R.log);
    if (changed) renderDrawer();
  });
}
export function showPop(card, L, anchor, tag, pinned, focus, tab) {
  var same = pop.slug === card.slug;
  pop.slug = card.slug; pop.tag = tag; pop.tab = tab || "card";
  if (tab === "edit" || tab === "read") { pop.mode = tab; pop.tab = "card"; }   // ✏️ designing
  if (!same) { pop.run = null; pop.runs = null; pop.noRun = null; pop.filter = "all"; pop.scroll = {}; }
  shadeEl.hidden = false;
  popEl.hidden = false;
  document.body.classList.add("tdr-open");
  renderDrawer();
  stopPollTimer();
  pop.timer = awaitedEvery(pollRun, 8000, true);
  if (pop.runs == null) fetchPreviousRuns().then(function (rows) {
    if (pop.slug !== card.slug) return;
    pop.runs = rows;
    if (pop.tab === "card") renderDrawer();
  });
  if (focus) { var xb = popEl.querySelector(".ty-pop-x"); if (xb) xb.focus(); }
}
export function hidePop(returnFocus) {
  stopPollTimer();
  if (popEl.hidden) return;
  if (SPEC.dirty && SPEC.slug === pop.slug) {     // ✎ unsaved spec: never just dropped
    if (autosaveOn() || window.confirm("Save your changes to the spec before closing?")) saveSpec();
    // either way the local draft stays until the server confirms the save
  }
  popEl.hidden = true;
  shadeEl.hidden = true;
  document.body.classList.remove("tdr-open");
  if (returnFocus && pop.tag && document.body.contains(pop.tag)) pop.tag.focus();
  pop.slug = pop.tag = null;
  pop.run = null; pop.runs = null; pop.noRun = null;
}
document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !popEl.hidden) hidePop(true); });

export function togglePop(card, L, anchor, tag, focus) {
  if (pop.slug === card.slug && !popEl.hidden) hidePop(false);
  else showPop(card, L, anchor, tag, true, focus);
}
// ⓘ Card · ¶ Spec · ≡ Log — the drawer's tabs on the card itself (Log once the card runs).
// Icons while the card is narrow, words once it is wide enough (a container query). Badges come
// from the run's own log: amber dot = HELD (needs you), amber number = reworks, green = live log.
var RUNINFO = {};                 // run id → runState(log), refreshed with the board's 8 s poll
export function cardTabs(card, L, anchor) {
  var strip = el("div", "ty-tabs");
  strip.dataset.slug = card.slug;
  var list = [["card", "i", "Card"], ["spec", "¶", "Spec"]];
  if (card.status === "in_progress") list.push(["log", "≡", "Log"]);
  strip.style.gridTemplateColumns = "repeat(" + list.length + ", minmax(0, 1fr))";
  list.forEach(function (tb) {
    var b = el("button", "ty-tab");
    b.type = "button";
    b.dataset.tab = tb[0];
    b.title = tb[2];
    b.setAttribute("aria-label", tb[2] + " — " + card.title);
    b.appendChild(el("span", "ic", tb[1]));
    b.appendChild(el("span", "lb", tb[2]));
    if (pop.slug === card.slug && pop.tab === tb[0]) b.setAttribute("aria-current", "true");
    b.addEventListener("click", function (e) {
      e.stopPropagation();
      if (pop.slug === card.slug && pop.tab === tb[0] && !popEl.hidden) hidePop(false);
      else showPop(card, L, anchor, b, true, e.detail === 0, tb[0]);
    });
    strip.appendChild(b);
  });
  paintBadges(strip, card);
  return strip;
}
function badge(cls, text, title) { var b = el("span", "bd " + cls, text); b.title = title; return b; }
function paintBadges(strip, card) {
  strip.querySelectorAll(".bd").forEach(function (x) { x.remove(); });
  var info = card.crew_id ? RUNINFO[card.crew_id] : null;
  var c = strip.querySelector('[data-tab="card"]'), l = strip.querySelector('[data-tab="log"]');
  if (info && info.held) c.appendChild(badge("warn", "", "Held — the run needs you"));
  else if (info && info.rework) c.appendChild(badge("warn", String(info.rework), "Reworks: " + info.rework));
  if (l) l.appendChild(badge("live", "", "Live log"));
}
function noteRun(card, log) {
  RUNINFO[card.crew_id] = runState(log);
  var strip = board.querySelector('.ty-tabs[data-slug="' + card.slug + '"]');
  if (strip) paintBadges(strip, card);
}
// Re-read each running card's log for its badges (≤ one per lane). Never re-draws the board.
export function refreshRunInfo() {
  (STATE.cards || []).forEach(function (card) {
    if (card.status !== "in_progress" || !card.crew_id || pop.slug === card.slug) return;
    fetchRun(card).then(function (R) { if (R) noteRun(card, R.log); });
  });
}

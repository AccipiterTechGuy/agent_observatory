/* train/board.js — the board: each /api/train/state answer applied (re-drawn only when the
 * engine moved something, never under the operator's hands), the columns, drag & drop, the
 * calibration window, ✅ bulk delete, the banner and its maiden departure, and + New card.
 */

import {
  board, calibEl, calibXEl, COLUMNS, el, getState, post, setState, STATE, STATE_FENCE, stateIsFresh, toast
} from "./core.js";
import { cardEl } from "./card.js";
import { laneColumn, PREVIEW_LANES, PREVIEW_NO_DROP, savedLaneCount } from "./lanes.js";
import { pop, popEl, refreshRunInfo, renderDrawer } from "./drawer.js";

// ✅ SHIPPED bulk-delete selection (slug -> true) — survives the 8 s poll re-render.
export var shipSel = Object.create(null);

// ---- calibration error window (shown while a departure needs calibration, hidden otherwise) ----
function renderCalibration() {
  if (!calibEl) return;
  var e = STATE.calibration_error;
  if (!e) { calibEl.hidden = true; return; }
  var titleEl = document.getElementById("tc-calib-title");
  var detailEl = document.getElementById("tc-calib-detail");
  // 🛤 one slot per lane: with lanes on, the window names the lane whose departure it is about.
  var lanePrefix = (savedLaneCount() > 1 && e.lane) ? "Lane " + e.lane + " — " : "";
  if (titleEl) titleEl.textContent = lanePrefix + ((e.kind === "model_no_match")
    ? "Model not found — needs calibration"
    : (e.kind === "preflight_failed")
      ? "Departure refused by pre-flight"      // ptyd down/full, or a codex boot screen
      : "Departure needs calibration");
  var who = [e.role, e.runtime].filter(Boolean).join(" · ");
  var mdl = e.model ? ("  →  " + e.model) : "";
  if (detailEl) detailEl.textContent = (who ? who + mdl + " — " : "") + (e.detail || "");
  calibEl.hidden = false;
}
if (calibXEl) calibXEl.addEventListener("click", function () {
  calibEl.hidden = true;                                   // hide immediately
  var e = STATE.calibration_error;                         // dismiss THIS lane's slot only
  post("/api/train/calibration/clear", (e && e.lane) ? { lane: e.lane } : {})
    .catch(function () { /* best-effort */ });
});

// T3: the FIRST time a poll shows any card 🚂 IN PROGRESS while the board's
// maiden_departure_played flag is still unset, play the banner video once (ever) and
// tell the server so it never plays again. maidenTriggered is a client-side latch on
// top of the server's idempotent flag, purely to avoid re-POSTing every refresh.
var maidenTriggered = false;
function maybeTriggerMaiden() {
  if (maidenTriggered) return;
  if (STATE.board && STATE.board.maiden_departure_played) return;
  var anyInProgress = (STATE.cards || []).some(function (c) { return c.status === "in_progress"; });
  if (!anyInProgress) return;
  maidenTriggered = true;
  window.TrainBanner.playMaiden();
  post("/api/train/maiden_played", {}).catch(function () { /* best-effort */ });
}

function applyState(d, requestedAt) {
  STATE_FENCE.appliedAt = Math.max(STATE_FENCE.appliedAt, requestedAt || 0);
  setState(d);
  if (!STATE.role_keys) STATE.role_keys = ["SU", "CO", "AU"];
  if (!STATE.optional_role_keys) STATE.optional_role_keys = [];   // an older server: no CO2 row
  if (!STATE.auto) STATE.auto = "auto";
  render();
  renderCalibration();
  maybeTriggerMaiden();
  refreshRunInfo();                  // the running cards' tab badges (held / reworks)
}
export function refresh() {
  var requestedAt = performance.now();   // monotonic: a clock jump cannot freeze the board
  return getState().then(function (d) {
    if (!d || d.ok === false) throw new Error((d && d.error) || "state load failed");
    if (!stateIsFresh(requestedAt)) return;          // a newer write/state already superseded it
    applyState(d, requestedAt);
  }).catch(function (e) { toast("Board load failed: " + e.message); });
}

// 🔄 LIVE BOARD — the top bar polls /api/train/state every 8s (see the AUTO-FEED switch below)
// and hands each answer here as a "train:state" event. The board re-draws only when what the
// ENGINE moves has changed (a card's column/lane/verdict/role step, a lane's run or hold, the
// lane count) — never for its own edits — and never under the operator's hands: not while a
// field on the board is focused or a card is being dragged. An open card drawer re-draws with
// it (renderDrawer). A skipped change is simply picked up by a later poll.
function engineSig(d) {
  var mins = function (h) { return h ? [h.run_id, h.kind, h.scope, Math.ceil((h.seconds_left || 0) / 60)] : null; };
  return JSON.stringify([
    (d.cards || []).map(function (c) {
      return [c.slug, c.status, c.lane, c.verdict, c.current_role, c.crew_id, c.sealed];
    }),
    (d.lanes_state || []).map(function (s) { return [s.lane, s.run_id, s.departing, mins(s.landing_hold)]; }),
    mins(d.landing_hold), d.restart_pending && d.restart_pending.run_id,
    d.board && d.board.lanes, d.calibration_error && d.calibration_error.kind,
  ]);
}
function busyHands() {
  var a = document.activeElement;
  if (a && a !== document.body && (board.contains(a) || popEl.contains(a))
      && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) return true;
  return !!board.querySelector(".dragging") || document.body.classList.contains("tdr-resizing");
}
window.addEventListener("train:state", function (ev) {
  var d = ev.detail;
  if (STATE.cards) refreshRunInfo();           // card badges (held / reworks) — no re-draw
  if (!d || d.ok === false || !STATE.cards || busyHands()) return;
  // an answer to a poll that started before the last write / applied state is stale (TRAINUI-12)
  if (typeof ev.requestedAt === "number" && !stateIsFresh(ev.requestedAt)) return;
  if (engineSig(d) !== engineSig(STATE)) applyState(d, ev.requestedAt);
});

// ---- drag & drop (HTML5) --------------------------------------------------
export var dragSlug = null;
export function cardBySlug(slug) {
  return (STATE.cards || []).filter(function (c) { return c.slug === slug; })[0] || null;
}
export function wireCardDrag(c) {
  c.addEventListener("dragstart", function (e) {
    // A drag must NOT start from an interactive control — otherwise selecting
    // text in the paste box, picking a dropdown, or clicking a button would be
    // hijacked into a card drag. preventDefault here lets the native control
    // behavior (text selection / focus) proceed instead.
    if (e.target.closest("input, textarea, select, button")) {
      e.preventDefault();
      return;
    }
    dragSlug = c.dataset.slug;
    c.classList.add("dragging");
    try { e.dataTransfer.setData("text/plain", dragSlug); } catch (_) {}
    e.dataTransfer.effectAllowed = "move";
  });
  c.addEventListener("dragend", function () {
    c.classList.remove("dragging");
    dragSlug = null;
    clearMarkers();
  });
}
export function clearMarkers() {
  Array.prototype.forEach.call(document.querySelectorAll(".tc-drop-marker"),
    function (m) { m.remove(); });
  // column lists, rail-yard lanes and photo slots all light up the same way
  Array.prototype.forEach.call(document.querySelectorAll(".drop-active"),
    function (l) { l.classList.remove("drop-active"); });
}
// A drop list holds full cards (.tc-card) or rail-yard lane cards (.ty-card).
var DROP_CARDS = ".tc-card:not(.dragging), .ty-card:not(.dragging)";
function placeMarker(list, y) {
  var marker = list.querySelector(".tc-drop-marker") || el("div", "tc-drop-marker");
  var cards = Array.prototype.slice.call(list.querySelectorAll(DROP_CARDS));
  var before = null;
  for (var i = 0; i < cards.length; i++) {
    var box = cards[i].getBoundingClientRect();
    if (y < box.top + box.height / 2) { before = cards[i]; break; }
  }
  if (before) list.insertBefore(marker, before);
  else list.appendChild(marker);
}
function markerIndex(list) {
  var kids = Array.prototype.slice.call(list.children);
  var idx = 0;
  for (var i = 0; i < kids.length; i++) {
    var k = kids[i];
    if (k.classList.contains("tc-drop-marker")) break;
    if ((k.classList.contains("tc-card") || k.classList.contains("ty-card"))
        && !k.classList.contains("dragging")) idx++;
  }
  return idx;
}
// `lane` (rail-yard lanes only): the lane the card is dropped on, sent with the move. The
// order index is the position WITHIN that lane — with one lane, the whole column.
export function wireColumnDrop(list, status, lane) {
  list.addEventListener("dragover", function (e) {
    if (!dragSlug || (lane && PREVIEW_LANES)) return;   // a lanes preview takes no drops
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    list.classList.add("drop-active");
    placeMarker(list, e.clientY);
  });
  list.addEventListener("dragleave", function (e) {
    if (!list.contains(e.relatedTarget)) {
      list.classList.remove("drop-active");
      var m = list.querySelector(".tc-drop-marker"); if (m) m.remove();
    }
  });
  list.addEventListener("drop", function (e) {
    e.preventDefault();
    var slug = dragSlug || (e.dataTransfer && e.dataTransfer.getData("text/plain"));
    var idx = markerIndex(list);
    clearMarkers();
    if (!slug) return;
    if (lane && PREVIEW_LANES) { toast(PREVIEW_NO_DROP); return; }
    // Seal gate (client-side courtesy; the store enforces it too): only a sealed
    // loadout may ride onto the rails. Guide the human instead of a server error.
    if (status === "on_rails") {
      var card = cardBySlug(slug);
      if (card && !card.sealed) {
        toast("Seal the loadout first — click ✓ Loadout Complete.");
        return;
      }
    }
    var body = { status: status, order: idx };
    if (lane) body.lane = lane;
    post("/api/train/card/" + slug + "/move", body)
      .then(function (d) { if (d && d.note) toast(d.note); refresh(); })
      .catch(function (err) { toast("Move failed: " + err.message); });
  });
}

// ---- board render ---------------------------------------------------------
export function render() {
  board.textContent = "";
  var byStatus = {};
  COLUMNS.forEach(function (col) { byStatus[col.key] = []; });
  (STATE.cards || []).forEach(function (c) {
    (byStatus[c.status] || (byStatus[c.status] = [])).push(c);
  });

  COLUMNS.forEach(function (col) {
    // 🚉 ON RAILS + 🚂 IN PROGRESS are lane columns: a train photo on top, lanes under it
    // (see laneColumn).
    if (col.key === "on_rails") { board.appendChild(laneColumn("station", byStatus)); return; }
    if (col.key === "in_progress") { board.appendChild(laneColumn("travel", byStatus)); return; }
    var cards = byStatus[col.key] || [];
    var colEl = el("div", "tc-col");
    colEl.dataset.status = col.key;

    var head = el("div", "tc-col-head");
    head.appendChild(el("span", "tc-col-icon", col.icon));
    head.appendChild(el("span", "tc-col-name", col.name));
    head.appendChild(el("span", "tc-col-count", String(cards.length)));
    colEl.appendChild(head);

    // The [+ New card] button lives PINNED at the top of DESIGNING — where new
    // cards land, fixed in place so it never moves as cards come and go (observed
    // 2026-07-05; replaces the easy-to-miss topbar text button).
    if (col.key === "designing") {
      var add = el("button", "btn tc-newcard", "+ New card");
      add.type = "button";
      add.title = "start a new spec card here in Designing";
      add.addEventListener("click", createCard);
      colEl.appendChild(add);
    }

    if (col.key === "shipped" && cards.length) colEl.appendChild(shipBar(cards));

    var list = el("div", "tc-list");
    list.dataset.status = col.key;
    if (!cards.length) {
      list.appendChild(el("div", "tc-empty", col.empty));
    } else {
      cards.forEach(function (card) { list.appendChild(cardEl(card, false)); });
    }
    wireColumnDrop(list, col.key);
    colEl.appendChild(list);
    board.appendChild(colEl);
  });
  if (pop.slug) renderDrawer();      // an open card drawer follows the board (moves, departs, ships)
}

// ---- ✅ SHIPPED bulk delete ------------------------------------------------
// [Select all] ticks every shipped card; untick the keepers, then [Delete selected].
// Deletes go one by one through the existing per-card endpoint.
function shipBar(cards) {
  // drop selections for cards that have left the column
  var live = Object.create(null);
  cards.forEach(function (c) { live[c.slug] = true; });
  Object.keys(shipSel).forEach(function (k) { if (!live[k]) delete shipSel[k]; });
  var n = Object.keys(shipSel).length;

  var bar = el("div", "tc-shipbar");
  var all = el("button", "btn tc-shipbtn", n === cards.length ? "☐ Unselect all" : "☑ Select all");
  all.type = "button";
  all.addEventListener("click", function () {
    if (n === cards.length) shipSel = Object.create(null);
    else cards.forEach(function (c) { shipSel[c.slug] = true; });
    render();
  });
  bar.appendChild(all);

  var del = el("button", "btn tc-shipbtn tc-shipdel", "🗑 Delete selected (" + n + ")");
  del.type = "button"; del.disabled = !n;
  del.addEventListener("click", function () {
    var slugs = Object.keys(shipSel);
    if (!slugs.length) return;
    if (!window.confirm("Delete " + slugs.length + " shipped card" + (slugs.length > 1 ? "s" : "") + "?")) return;
    del.disabled = true; all.disabled = true;
    var failed = 0;
    slugs.reduce(function (p, slug) {
      return p.then(function () {
        return post("/api/train/card/" + slug + "/delete", {})
          .then(function () { delete shipSel[slug]; })
          .catch(function () { failed++; });
      });
    }, Promise.resolve()).then(function () {
      if (failed) toast("Delete failed for " + failed + " card" + (failed > 1 ? "s" : ""));
      refresh();
    });
  });
  bar.appendChild(del);
  return bar;
}

// ---- banner: photo default; muted-video swap capability (inert in T1) -----
// Built now so T3 can call TrainBanner.playMaiden() on the real first departure;
// in T1 nothing calls it, so the static photo always shows. Falls back to the
// photo instantly when the flag is already set or the video errors.
var TrainBanner = (function () {
  var img = document.getElementById("train-banner-img");
  var vid = document.getElementById("train-banner-video");
  function showPhoto() { if (vid) { try { vid.pause(); } catch (_) {} vid.hidden = true; } if (img) img.hidden = false; }
  function playMaiden() {
    if (!vid || !img) return;
    // already played once ever, or no source -> stay on the photo
    if (STATE.board && STATE.board.maiden_departure_played) { showPhoto(); return; }
    vid.hidden = false; img.hidden = true;
    vid.addEventListener("error", showPhoto, { once: true });
    vid.addEventListener("ended", showPhoto, { once: true });
    var p = vid.play();
    if (p && p.catch) p.catch(showPhoto);   // autoplay blocked -> photo
  }
  if (vid) vid.addEventListener("error", showPhoto);
  showPhoto();
  return { showPhoto: showPhoto, playMaiden: playMaiden };
})();
window.TrainBanner = TrainBanner;   // T3 trigger hook (inert in T1)

// ---- new card (the pinned button at the top of the DESIGNING column) ------
function createCard() {
  post("/api/train/card", { title: "New spec" }).then(function (d) {
    return refresh().then(function () {
      // focus the fresh card's title so the human can name it immediately
      var node = board.querySelector('.tc-card[data-slug="' + d.card.slug + '"] input.tc-title');
      if (node) { node.focus(); node.select(); }
    });
  }).catch(function (e) { toast("Create failed: " + e.message); });
}

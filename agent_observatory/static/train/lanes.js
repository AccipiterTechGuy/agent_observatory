/* train/lanes.js — 🛤 the rail yard: 🚉 ON RAILS + 🚂 IN PROGRESS as 1–3 lanes — the lane
 * switch and its preview, the lane photos, the waiting and running lane cards, and the
 * 🛬 landing-hold strip.
 */

import { ASSET_V, COLUMNS, el, elapsedSince, post, STATE, toast } from "./core.js";
import {
  cardBySlug, clearMarkers, dragSlug, refresh, render, wireCardDrag, wireColumnDrop
} from "./board.js";
import { cardTabs, moveCard, togglePop } from "./drawer.js";

// ---- 🛬 landing hold strip (the DEPARTURE GATE, rendered) -------------------
// Server-computed (conveyor_engine.landing via /api/train/state) so the page never has to
// reason about run.json or the autoclose timer — it just says what the gate says.
function holdEl(hold) {
  var wrap = el("div", "tc-hold");
  wrap.appendChild(el("span", "tc-hold-icon", "🛬"));
  var body = el("div", "tc-hold-body");
  body.appendChild(el("div", "tc-hold-title", "Holding — a run is landing"));
  body.appendChild(el("div", "tc-hold-run",
    "run " + (hold.run_id || "?") + (hold.card_slug ? " · " + hold.card_slug : "")));
  var open = (hold.waiting_on || []).join(", ") || "none recorded";
  // Local wall-clock formatter — the browser's timezone IS the operator's local time.
  var fmtLocal = function (d) {
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  };
  if (hold.seconds_left == null) {
    // An ACTIVE (still-running) run's window has NO ceiling — never invent a "≤0 min" one.
    // The only honest time we can give is the autoclose delay that starts AT ship.
    var delay = window.__trainAutocloseMin;
    var closeNote = "";
    if (window.__trainAutocloseOn && typeof delay === "number") {
      // Simple local-clock read: now + delay = the clear-by time IF it shipped right now.
      // Re-rendered every poll, so the shown clock slides with "now" until the real ship.
      var ifNow = new Date(Date.now() + delay * 60 * 1000);
      closeNote = " After it ships, panes autoclose within ~" + delay
        + " min (shipped right now → cleared by ~" + fmtLocal(ifNow) + ").";
    } else if (window.__trainAutocloseOn === false) {
      closeNote = " Pane autoclose is OFF — after ship, this hold clears only when panes are closed by hand.";
    }
    body.appendChild(el("div", "tc-hold-why",
      "Panes still open: " + open + ". This run is still ACTIVE mid-landing — the next train "
      + "departs once it ships and its panes close." + closeNote
      + " No card is lost; departure is automatic."));
  } else {
    var mins = Math.max(0, Math.ceil((hold.seconds_left || 0) / 60));
    var deadline = new Date(Date.now() + (hold.seconds_left || 0) * 1000);
    body.appendChild(el("div", "tc-hold-why",
      "Panes still open: " + open + ". The next train departs the moment they close — or by ~"
      + fmtLocal(deadline) + " (≤" + mins + " min) at the pane-autoclose ceiling. "
      + "No card is lost; departure is automatic."));
  }
  // 🛤 With 2–3 lanes this strip only ever carries an R2 hold: the landing run will restart
  // the observatory, which stops every lane's engine — so every lane waits, not just its own.
  if (savedLaneCount() > 1) {
    body.firstChild.textContent = "Holding every lane — a run is landing";
    body.appendChild(el("div", "tc-hold-why",
      "Its landing restarts the observatory, which stops every lane — so no lane departs until it is done."));
  }
  wrap.appendChild(body);
  return wrap;
}
// A QUEUED observatory restart (R2): it fires once no lane is departing or running, and until
// it has, no train departs on any lane.
function restartEl(pend) {
  var wrap = el("div", "tc-hold");
  wrap.appendChild(el("span", "tc-hold-icon", "🔁"));
  var body = el("div", "tc-hold-body");
  body.appendChild(el("div", "tc-hold-title", "Holding every lane — observatory restart queued"));
  body.appendChild(el("div", "tc-hold-run", "run " + (pend.run_id || "?")));
  body.appendChild(el("div", "tc-hold-why",
    "The restart runs once no lane is departing or running; trains already out keep going. "
    + "No card is lost; departure resumes by itself after the restart."));
  wrap.appendChild(body);
  return wrap;
}
// 🛬 A landing that holds only ITS OWN lane (R3, 2–3 lanes), from lanes_state — shipped runs
// only, the same display rule as the board strip. Drawn on that lane; the others run on.
function laneHold(L) {
  if (savedLaneCount() <= 1) return null;           // 1 lane: the board strip says it
  var s = (STATE.lanes_state || []).filter(function (x) { return x.lane === L; })[0];
  var h = s && s.landing_hold;
  return (h && h.scope !== "all" && h.kind !== "restart" && h.seconds_left != null) ? h : null;
}
function laneHoldEl(h, L) {
  var mins = Math.max(0, Math.ceil((h.seconds_left || 0) / 60));
  var d = el("div", "ty-hold");
  d.appendChild(el("b", "", "🛬 Landing"));
  d.appendChild(el("span", "", "≤" + mins + " min"));
  d.title = "Lane " + L + " is holding: run " + (h.run_id || "?")
    + (h.card_slug ? " · " + h.card_slug : "") + " is landing — panes still open: "
    + ((h.waiting_on || []).join(", ") || "none recorded")
    + ". Only lane " + L + " waits; the other lanes depart as normal. Clears when those panes"
    + " close, or at the pane-autoclose ceiling.";
  return d;
}

// ---- 🛤 LANE COLUMNS — ON RAILS + IN PROGRESS, 1–3 lanes (2026-10-02) -------------------
// Each of the two columns opens with a photo showing as many trains as the board has lanes
// (static/train_art/lanes/: a station for ON RAILS, trains on the line for IN PROGRESS) and
// splits into that many lanes below it, each as wide as its train in the photo, so every train
// sits over its own lane. The lane switch (lamps 1–3) sits in the ON RAILS header. Cards are
// compact (short name, 🎫 chip, ⓘ tag); the ⓘ popover carries everything the full card shows.
// Lamps above STATE.lanes_supported only PREVIEW their layout in this browser (see laneLamps):
// the engine runs one train per lane, up to lanes_supported (3).
// Spec: docs/todo/CREW_TRAIN_LANES.md.
// Photo geometry per column kind and lane count. slots: photo strips with the 1-lane station's
// empty second track; center: one lane centred under a 2-lane-wide photo; trains: where each
// lane's train sits (fraction of the width) — slot edges fall halfway between trains, and the
// light streaks run beside them; hw: half a train's width, as a fraction.
var LANE_GEO = {
  station: { 1: { ar: 1584 / 1248, slots: 2 },
             2: { ar: 1584 / 1248, trains: [0.31, 0.68] },
             3: { ar: 1584 / 1248, trains: [0.14, 0.50, 0.80] } },
  travel:  { 1: { ar: 1584 / 1248, center: true, trains: [0.5], hw: 0.09 },
             2: { ar: 1584 / 1248, trains: [0.28, 0.70], hw: 0.115 },
             3: { ar: 1584 / 1248, trains: [0.155, 0.50, 0.845], hw: 0.11 } }
};
export var PREVIEW_LANES = (function () {
  try {
    var v = parseInt(new URLSearchParams(location.search).get("preview_lanes"), 10);
    return (v >= 1 && v <= 3) ? v : 0;
  } catch (_) { return 0; }
})();
export var PREVIEW_NO_DROP = "Preview only — drops onto the lanes are off. Click lamp 1 to go back.";
function lanesSupported() {
  var n = STATE.lanes_supported;
  return (typeof n === "number" && n >= 1) ? Math.min(3, n) : 1;
}
// The board's saved lane count (what the engine runs) vs what this browser shows (a preview wins).
export function savedLaneCount() {
  var n = (STATE.board || {}).lanes;
  n = (typeof n === "number" && n >= 1) ? Math.min(3, n) : 1;
  return Math.min(n, lanesSupported());
}
export function laneCount() { return PREVIEW_LANES || savedLaneCount(); }
// A card with no lane (every card before lanes, and every card with 1 lane) rides lane 1.
export function cardLane(c, N) {
  var l = c.lane;
  return (typeof l === "number" && l >= 1 && l <= N) ? l : 1;
}
export function laneVar(n) { return "var(--lane-" + n + ")"; }
function slotCount(N, kind) { var g = LANE_GEO[kind][N]; return g.slots || (g.center ? 1 : N); }
function slotCols(g, n) {
  if (!g.trains || g.slots || g.center) return "repeat(" + n + ", minmax(0, 1fr))";
  var b = [0];
  for (var i = 0; i < g.trains.length - 1; i++) b.push((g.trains[i] + g.trains[i + 1]) / 2);
  b.push(1);
  return b.slice(1).map(function (x, i) { return ((x - b[i]) * 100).toFixed(2) + "%"; }).join(" ");
}
// The crew pane badge — "Train 2 CO" — the same text the Terminal grid shows (api/pane_live.py).
export function paneName(L, role) { return lanesSupported() > 1 ? "Train " + L + " " + role : "Train " + role; }
// The lane a card's 🎫 colour already rides (0 = none) — one colour never splits across lanes.
export function colourLane(card, N) {
  if (card.track == null) return 0;
  var hit = (STATE.cards || []).filter(function (x) {
    return x !== card && x.track === card.track
      && (x.status === "on_rails" || x.status === "in_progress" || x.status === "blocked");
  })[0];
  return hit ? cardLane(hit, N) : 0;
}

// ---- lane cards ----------------------------------------------------------------------------
// A short name splits at " · ": the code on top ("07b"), the rest below ("Archive readers").
// Without one the full title shows, clamped to three lines (the popover has all of it).
function nameBlock(card, node) {
  var s = (card.short_title || "").trim();
  if (!s) { node.appendChild(el("div", "ty-title", card.title)); return; }
  var parts = s.split(" · ");
  node.appendChild(el("div", "ty-code", parts[0]));
  if (parts.length > 1) node.appendChild(el("div", "ty-rest", parts.slice(1).join(" · ")));
}
// Top-down train for this lane (blue / gold / purple). Sits under the card header.
// "next", not "head": app.css .head is the talk-page stage and would stretch the card.
function trainView(L) {
  var img = el("img", "ty-train");
  img.src = "/static/train_art/lanes/top_" + L + ".webp" + (ASSET_V ? "?v=" + ASSET_V : "");
  img.alt = "";
  img.draggable = false;
  return img;
}
function waitCard(card, L, i) {
  var c = el("article", "ty-card" + (i === 0 ? " next" : ""));
  c.dataset.slug = card.slug;
  c.setAttribute("draggable", "true");
  c.style.setProperty("--lane", laneVar(L));
  var top = el("div", "ty-top");
  top.appendChild(i === 0 ? el("span", "ty-badge", "Next") : el("span", "ty-n", "#" + (i + 1)));
  c.appendChild(top);
  nameBlock(card, c);
  if (card.track) c.appendChild(el("span", "tc-chip tc-tchip tc-tchip-" + card.track, "🎫 T" + card.track));
  c.appendChild(trainView(L));
  var tabs = cardTabs(card, L, c);
  c.appendChild(tabs);
  c.addEventListener("click", function () { togglePop(card, L, c, tabs.firstChild, false); });
  wireCardDrag(c);
  return c;
}
// The running train. Not draggable — 🚂 IN PROGRESS is engine-owned. Steps light the role
// the run is on now (server: run.json's newest open pane); unknown = no step row.
function runCard(card, L, waiting) {
  var c = el("article", "ty-card run" + (waiting ? " waiting" : ""));
  c.dataset.slug = card.slug;
  c.style.setProperty("--lane", laneVar(L));
  var top = el("div", "ty-top");
  var live = el("span", "ty-live");
  live.appendChild(el("i"));
  live.appendChild(document.createTextNode(elapsedSince(card.updated_at)));
  top.appendChild(live);
  c.appendChild(top);
  nameBlock(card, c);
  var ORDER = ["CO", "AU", "SU"];   // the order a run reaches its roles
  var at = ORDER.indexOf(card.current_role);
  if (at >= 0) {
    var steps = el("div", "ty-steps");
    ORDER.forEach(function (r, i) {
      steps.appendChild(el("span", "ty-step" + (i === at ? " on" : i < at ? " done" : ""), r));
    });
    c.appendChild(steps);
  }
  if (waiting) c.appendChild(el("span", "ty-n", "🚦 waiting"));
  c.appendChild(trainView(L));
  var tabs = cardTabs(card, L, c);
  c.appendChild(tabs);
  c.addEventListener("click", function () { togglePop(card, L, c, tabs.firstChild, false); });
  return c;
}

// ---- the yard ------------------------------------------------------------------------------
// The lane switch: three small lamps in the ON RAILS header, next to its name. Tooltips say
// what each does; a dashed amber ring marks a ?preview_lanes preview (nothing saved).
// A lamp at or below lanes_supported sets the board's REAL lane count (POST /api/train/lanes).
// A lamp ABOVE it (none while lanes_supported is 3) PREVIEWS that layout in this browser:
// photos, lanes and cards re-draw, nothing is saved, and drops onto the lanes are off (a drop
// onto ON RAILS is a real move, and with AUTO-FEED on it departs). Lamp 1 — or any real lane
// count — leaves the preview. ?preview_lanes=N in the URL keeps a preview across reloads.
function setPreview(n) {
  PREVIEW_LANES = n;
  try {
    var u = new URL(location.href);
    if (n) u.searchParams.set("preview_lanes", String(n));
    else u.searchParams.delete("preview_lanes");
    history.replaceState(null, "", u.pathname + u.search + u.hash);
  } catch (_) { /* the preview still works, it just won't survive a reload */ }
  render();
}
function laneLamps(N) {
  var g = el("div", "ty-lamps" + (PREVIEW_LANES ? " preview" : ""));
  g.setAttribute("role", "radiogroup");
  g.setAttribute("aria-label", "number of lanes");
  if (PREVIEW_LANES) g.title = "Preview — nothing is saved and drops onto the lanes are off. Click 1 to go back.";
  for (var n = 1; n <= 3; n++) {
    (function (n) {
      var preview = n > lanesSupported();
      var b = el("button", "ty-lamp" + (n <= N ? " lit" : "") + (n === N ? " sel" : "") + (preview ? " pv" : ""), String(n));
      b.type = "button";
      b.style.setProperty("--lane", laneVar(n));
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(n === N));
      b.title = preview
        ? "Preview " + n + " lanes — nothing is saved; the “Crew Train lanes” card makes it real"
        : (n === 1 ? "1 lane — one train at a time" : n + " lanes — " + n + " trains at once");
      b.addEventListener("click", function () {
        if (preview) {
          if (PREVIEW_LANES !== n) {
            setPreview(n);
            toast("Preview: " + n + " lanes — nothing is saved, drops onto the lanes are off. Click 1 to go back.");
          }
          return;
        }
        if (PREVIEW_LANES) setPreview(0);           // a real lane count leaves the preview
        if (n === savedLaneCount()) return;
        post("/api/train/lanes", { lanes: n }).then(refresh)
          .catch(function (e) { toast("Lanes not changed: " + e.message); });
      });
      g.appendChild(b);
    })(n);
  }
  return g;
}
function wireSlotDrop(slot, L) {
  slot.addEventListener("dragover", function (e) {
    if (!dragSlug || PREVIEW_LANES) return;   // a lanes preview takes no drops
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    slot.classList.add("drop-active");
  });
  slot.addEventListener("dragleave", function (e) {
    if (!slot.contains(e.relatedTarget)) slot.classList.remove("drop-active");
  });
  slot.addEventListener("drop", function (e) {
    e.preventDefault();
    var slug = dragSlug || (e.dataTransfer && e.dataTransfer.getData("text/plain"));
    clearMarkers();
    var card = slug && cardBySlug(slug);
    if (!card) return;
    if (PREVIEW_LANES) { toast(PREVIEW_NO_DROP); return; }
    if (!card.sealed) { toast("Seal the loadout first — click ✓ Loadout Complete."); return; }
    moveCard(card, { status: "on_rails", lane: L });   // no order → the end of that lane
  });
}
function streaksFor(N, g, runs) {
  var sk = el("div", "ty-streaks");
  for (var L = 1; L <= N; L++) {
    if (!runs[L]) continue;
    var c = g.trains[L - 1];
    [[-g.hw - 0.05, 1.3, 0], [-g.hw - 0.015, 1.7, .6], [g.hw + 0.015, 1.2, .3], [g.hw + 0.05, 1.6, .9]]
      .forEach(function (s) {
        var i = el("i", "ty-streak");
        i.style.left = ((c + s[0]) * 100).toFixed(1) + "%";
        i.style.setProperty("--lane", laneVar(L));
        i.style.setProperty("--d", s[1] + "s");
        i.style.setProperty("--dl", "-" + s[2] + "s");
        sk.appendChild(i);
      });
  }
  return sk;
}
function masterEl(kind, N, lanes) {
  var g = LANE_GEO[kind][N];
  var n = slotCount(N, kind);
  var m = el("div", "ty-master " + kind + (n > N ? " has-off" : ""));
  m.style.setProperty("--ar", g.ar);
  var img = el("img");
  img.src = "/static/train_art/lanes/" + kind + "_" + N + ".webp" + (ASSET_V ? "?v=" + ASSET_V : "");
  img.alt = N + (N === 1 ? " train " : " trains ") + (kind === "station" ? "waiting at the station" : "on the line");
  img.draggable = false;
  m.appendChild(img);
  if (kind === "travel") {
    var runs = {};
    for (var r = 1; r <= N; r++) runs[r] = lanes[r].run.length > 0;
    m.appendChild(streaksFor(N, g, runs));
  }
  var slots = el("div", "ty-slots");
  slots.style.gridTemplateColumns = slotCols(g, n);
  for (var L = 1; L <= N; L++) {
    var s = el("div", "ty-slot");
    s.style.setProperty("--lane", laneVar(L));
    var busy = kind === "station" ? lanes[L].wait.length > 0 : lanes[L].run.length > 0;
    var held = kind === "station" && laneHold(L);
    if (held) s.classList.add("held");
    if (!busy) {
      s.classList.add("veil");
      s.appendChild(el("div", "ty-empty", held ? "Landing" : kind === "station" ? "Empty" : "Clear"));
    }
    var pill = el("span", "ty-pill");
    pill.appendChild(el("i"));
    pill.appendChild(document.createTextNode(String(L)));
    s.appendChild(pill);
    if (kind === "station") wireSlotDrop(s, L);
    slots.appendChild(s);
  }
  for (var x = N + 1; x <= n; x++) slots.appendChild(el("div", "ty-slot off"));
  m.appendChild(slots);
  return m;
}
function yardCol(kind, N, lanes) {
  var col = el("div", "tc-col ty-col" + (N === 1 ? " one" : ""));
  col.dataset.status = kind === "station" ? "on_rails" : "in_progress";
  col.appendChild(masterEl(kind, N, lanes));
  var g = LANE_GEO[kind][N];
  var grid = el("div", "ty-lanes");
  // Lane columns are as wide as every other board column: the photo fills the column and each
  // lane takes its share of the photo's width, so every train still sits over its own lane
  // (1-lane In Progress: one lane, half the width, centred under the mid-frame train).
  grid.style.gridTemplateColumns = g.center ? "minmax(0, 50%)"
    : "repeat(" + slotCount(N, kind) + ", minmax(0, 1fr))";
  if (g.center) grid.style.justifyContent = "center";
  for (var L = 1; L <= N; L++) {
    var lane = el("div", "ty-lane");
    lane.style.setProperty("--lane", laneVar(L));
    if (kind === "station") {
      var q = lanes[L].wait;
      lane.appendChild(el("div", "ty-sig", q.length ? q.length + " waiting" : ""));
      var hold = laneHold(L);
      if (hold) lane.appendChild(laneHoldEl(hold, L));
      if (q.length) q.forEach(function (c, i) { lane.appendChild(waitCard(c, L, i)); });
      else lane.appendChild(el("div", "ty-lane-empty", "Drop here"));
      wireColumnDrop(lane, "on_rails", L);
    } else {
      var rs = lanes[L].run;
      lane.appendChild(el("div", "ty-sig", rs.length ? "Train " + L : ""));
      if (rs.length) rs.forEach(function (c, i) { lane.appendChild(runCard(c, L, i > 0)); });
      else lane.appendChild(el("div", "ty-lane-empty", "Rail clear"));
    }
    grid.appendChild(lane);
  }
  col.appendChild(grid);
  return col;
}
// Both lane columns sort the same cards into the same lanes.
function laneBuckets(byStatus, N) {
  var lanes = {};
  for (var L = 1; L <= N; L++) lanes[L] = { wait: [], run: [] };
  (byStatus.on_rails || []).forEach(function (c) { lanes[cardLane(c, N)].wait.push(c); });
  (byStatus.in_progress || []).forEach(function (c) { lanes[cardLane(c, N)].run.push(c); });
  return lanes;
}
// 🚉 ON RAILS and 🚂 IN PROGRESS are each their own board column, as wide as the others. The
// lane switch sits in the ON RAILS header, next to its name — where cards enter a lane.
export function laneColumn(kind, byStatus) {
  var N = laneCount();
  var key = kind === "station" ? "on_rails" : "in_progress";
  var meta = COLUMNS.filter(function (c) { return c.key === key; })[0];
  var col = yardCol(kind, N, laneBuckets(byStatus, N));   // .tc-col .ty-col: photo + lanes
  var head = el("div", "tc-col-head");
  head.appendChild(el("span", "tc-col-icon", meta.icon));
  head.appendChild(el("span", "tc-col-name", meta.name));
  if (kind === "station") head.appendChild(laneLamps(N));
  head.appendChild(el("span", "tc-col-count", String((byStatus[key] || []).length)));
  var top = [head];
  if (kind === "station") {
    // 🛬 THE DEPARTURE GATE, said out loud where the operator looks for it: while a shipped
    // run is still LANDING (its supervisor is merging/pushing and about to deploy-restart the
    // observatory), the next queued card does NOT depart — a silent non-departure is exactly
    // the confusion this strip exists to kill. It clears itself when the window does. DISPLAY
    // RULE (operator ruling 2026-07-19; the GATE itself stays status-blind — this filters only
    // the strip): it appears ONLY after the supervisor's PASS, i.e. when the run has SHIPPED
    // and the countdown is real (seconds_left set).
    // 🛤 With 2–3 lanes the server sends here only a hold that stops EVERY lane (R2); a
    // landing that holds just its own lane (R3) is drawn on that lane (laneHold). A QUEUED
    // observatory restart (R2) has no countdown, so it gets its own strip.
    if (STATE.restart_pending) {
      top.push(restartEl(STATE.restart_pending));
    } else if (STATE.landing_hold && STATE.landing_hold.seconds_left != null) {
      top.push(holdEl(STATE.landing_hold));
    }
  }
  top.reverse().forEach(function (n) { col.insertBefore(n, col.firstChild); });
  return col;
}

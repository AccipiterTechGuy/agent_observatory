/*
 * pty_grid.js — the NEW observatory UI: a grid of REAL xterm.js terminals, one per ptyd
 * session, each attached to the live PTY stream over WS /ws/{id}. Full ANSI/alt-screen
 * fidelity — full ANSI, no grid truncation.
 *
 * Endpoints: GET /api/terminals (list) · WS /ws/{id} (live stream + keystrokes/resize)
 *            POST /api/terminal/new {agent} · /api/pane/{id}/stop · /api/pane/{id}/close
 *
 * Scaling discipline (from the build plan §10.1 / A8 research):
 *  - canvas renderer (default; NO WebGL addon) -> 0 WebGL contexts, sidesteps the ~16/page cap.
 *  - lazy-attach: only open a WS for tiles in/near the viewport (IntersectionObserver);
 *    cap concurrently-attached terminals (MAX_LIVE); offscreen tiles detach.
 *  - guard every fit(): never fit a hidden/zero-size container (FitAddon throws / sends a
 *    bogus 1x1 resize that corrupts a live TUI). Only POST /resize when cols/rows change.
 *  - dispose hard on close: term.dispose() + ws.close() tied to the session leaving the list.
 */
const enc = new TextEncoder();
const PANE_GRID_DEFAULTS = Object.freeze({
  max_live: 6, scrollback: 3000, detached_render: "snapshot",
  attach_margin_px: 200, repaint_ms: 500,
});
let paneGrid = Object.assign({}, PANE_GRID_DEFAULTS);
const tiles = new Map();             // sid -> {el, term, fit, ws, attached, lastCols, lastRows, alive}
let dirtySequence = 0;               // monotonic ordering for least-recently-dirty cap eviction

// CLIs probe terminal fg/bg/cursor colour (OSC 10/11/12) on startup and xterm auto-answers with our
// theme colour; agents like hermes don't consume the reply on stdin — they ECHO it into their input
// box as literal "]11;rgb:0b0b/0e0e/1414" junk. We swallow the query at the parser AND strip any reply
// from the keystroke stream (below). NARROW on purpose: only the 3 colour OSCs, never DA/CPR which a
// TUI may legitimately branch on. A human never types a raw ESC]11;rgb:… so this can't eat real input.
const OSC_COLOR_REPLY = /\x1b\]1[012];[^\x07\x1b]*(?:\x07|\x1b\\)/g;
// Device-attributes replies (DA1 `ESC[?1;2c`, DA2 `ESC[>0;276;0c`, DA3): xterm answers a `CSI c` query, and on
// attach it replays the pane's history, so an old query gets a fresh answer that lands in the agent's prompt as
// typed text (seen 2026-10-18: `[?1;2c` before a Hermes message). The agent already got (or gave up on) its
// answer when it started; a viewer must never send one.
const TERM_ID_REPLY = /\x1b\[[?>=][\d;]*c/g;

// ---- floating-window manager: drag (header) + resize (corner) + persistence -----------
// Tiles are absolutely positioned in #grid; the operator can move them around and expand
// them from the bottom-right corner. Geometry is saved per session-id in localStorage so a
// layout survives polls + reloads.
let zTop = 10;
const POS_KEY = "obs.pty.geom";
function loadGeom() { try { return JSON.parse(localStorage.getItem(POS_KEY) || "{}"); } catch (e) { return {}; } }
function saveGeom(sid, patch) {
  const all = loadGeom();
  all[sid] = Object.assign({}, all[sid], patch);
  try { localStorage.setItem(POS_KEY, JSON.stringify(all)); } catch (e) {}
}
function bringToFront(el) { el.style.zIndex = ++zTop; }

// "Arrange" button (this page only): reset every tile to the default small size and pack
// them edge-to-edge from the top-left corner, row by row, in tile (= spawn) order. Saves the
// computed geometry so the tidy layout survives polls/reloads like a manual move would.
const DEF_W = 900, DEF_H = 700, GAP = 8, PAD = 8;
// Stable per-pane numbering now lives in the shared pane_num.js (localStorage "obs.pty.num")
// so the HoloChat picker shows the SAME number as a grid tile. pane_num.js MUST load first.
if (!window.PaneNum) console.error("pty_grid.js: pane_num.js must be loaded BEFORE pty_grid.js");
const numFor = (sid) => window.PaneNum.numFor(sid);
const freeNum = (sid) => window.PaneNum.freeNum(sid);
function renumber() {
  for (const [sid, t] of tiles) {
    const n = t.el.querySelector(".num");
    if (n) n.textContent = numFor(sid);
  }
}
// FOLLOW THE ZOOM (2026-11-21). Tiles are sized in CSS px, so browser zoom (Ctrl/Cmd -) only
// scales them: the PTY's cols/rows never change, and the grid gets WIDER in CSS px. Arrange
// already packed as many 900px columns as fit, but nothing re-ran it, so a zoomed-out page kept
// 2 columns. Now the layout has a MODE, kept per browser:
//   "auto"   — set by Arrange. When the number of columns that fit changes (zoom or window width),
//              the tiles are packed again in panel order. A new tile takes the first free slot.
//   "manual" — set the moment the operator drags a tile or resizes it from the corner. Nothing is
//              moved by zoom again until Arrange is pressed. This keeps a hand-made layout safe.
// No saved mode (first load after this shipped): "auto" only when this browser has no saved tile
// geometry at all; anyone with a saved layout stays "manual" until they press Arrange once. That
// guess is stored at once: the tiles placed from then on save geometry, and an unstored guess
// would read "manual" on the next load.
// The mode is shared by every tab of the page (one localStorage): a tab that switches it tells the
// others through the `storage` event, so a tab left in auto never repacks over a drag made in
// another tab. Pinch-zoom on a trackpad magnifies without changing the layout width: no repack.
const LAYOUT_KEY = "obs.pty.layout";
function loadLayoutMode() {
  let v = null;
  try { v = localStorage.getItem(LAYOUT_KEY); } catch (e) {}
  if (v === "auto" || v === "manual") return v;
  v = Object.keys(loadGeom()).length ? "manual" : "auto";
  try { localStorage.setItem(LAYOUT_KEY, v); } catch (e) {}
  return v;
}
let layoutMode = loadLayoutMode();
let arrangedCols = 0;   // column count of the last pack; 0 = not packed since this page loaded
function paintLayoutMode() {
  const b = document.querySelector(".arrange-tiles");
  if (!b) return;
  const auto = layoutMode === "auto";
  b.classList.toggle("on", auto);
  b.setAttribute("aria-pressed", auto ? "true" : "false");
  b.title = auto
    ? "Panels are arranged and follow the zoom: zoom out (Ctrl/Cmd −) for more columns.\n" +
      "Dragging or resizing a panel keeps your layout and stops this until you click Arrange again."
    : "Arrange panels at the default size, packed from the top-left in order,\n" +
      "and keep them packed when you zoom in or out.";
}
function setLayoutMode(mode) {
  layoutMode = mode;
  if (mode !== "auto") arrangedCols = 0;
  try { localStorage.setItem(LAYOUT_KEY, mode); } catch (e) {}
  paintLayoutMode();
}

// How many DEF_W columns fit across the grid right now (CSS px, so zoom changes it).
function gridCols() {
  const grid = $("#grid");
  const avail = Math.max((grid ? grid.clientWidth : 0) - PAD * 2, DEF_W);
  return Math.max(1, Math.floor((avail + GAP) / (DEF_W + GAP)));
}
function slotXY(i, cols) {
  return { left: PAD + (i % cols) * (DEF_W + GAP), top: PAD + Math.floor(i / cols) * (DEF_H + GAP) };
}

function arrangeTiles() {
  const cols = gridCols();
  const ordered = [...tiles.entries()].sort((a, b) => numFor(a[0]) - numFor(b[0]));
  const all = loadGeom();   // one read + one write for the whole pack, not one per tile
  let i = 0;
  for (const [sid, t] of ordered) {
    const { left, top } = slotXY(i, cols);
    t.el.style.left = left + "px"; t.el.style.top = top + "px";
    t.el.style.width = DEF_W + "px"; t.el.style.height = DEF_H + "px";
    all[sid] = Object.assign({}, all[sid], { left, top, width: DEF_W, height: DEF_H });
    safeFit(t);
    i++;
  }
  try { localStorage.setItem(POS_KEY, JSON.stringify(all)); } catch (e) {}
  arrangedCols = cols;
  setLayoutMode("auto");
}

// Auto mode only: pack again when the column count changed since the last pack. Called on a
// grid size change (zoom / window) and after a poll adds tiles (covers the first load).
function reflowForWidth() {
  if (layoutMode !== "auto" || !tiles.size) return;
  if (gridCols() !== arrangedCols) arrangeTiles();
}

// First slot on the current-zoom lattice where this tile (at its own size) overlaps no other tile.
// Reads boxes from inline styles (set by placeTile/arrange/drag), so it costs no layout. `skip`
// holds tiles of the same poll that are not placed yet: they have no real box to avoid.
const pxOr = (v, d) => { const n = parseFloat(v); return Number.isFinite(n) ? n : d; };
function freeSlot(el, skip) {
  const cols = gridCols();
  const myW = pxOr(el.style.width, DEF_W), myH = pxOr(el.style.height, DEF_H);
  const boxes = [];
  for (const t of tiles.values()) {
    if (t.el === el || (skip && skip.has(t.el))) continue;
    const s = t.el.style;
    boxes.push([pxOr(s.left, 0), pxOr(s.top, 0), pxOr(s.width, DEF_W), pxOr(s.height, DEF_H)]);
  }
  const limit = (boxes.length + 1) * 16 + cols;   // a few huge manual tiles can cover many slots
  for (let i = 0; i < limit; i++) {
    const { left, top } = slotXY(i, cols);
    const hit = boxes.some(([l, tp, w, h]) =>
      l < left + myW && l + w > left && tp < top + myH && tp + h > top);
    if (!hit) return { left, top };
  }
  return slotXY(limit, cols);
}

// Size + saved place for a NEW tile. Returns false when it still needs a free slot: those are
// placed by placeInFreeSlots() once the whole poll's tiles exist, so a tile with no saved place
// can never take the spot of a tile with one that happens to be created after it.
function placeTile(el, sid) {
  el.style.zIndex = ++zTop;
  if (layoutMode === "auto") {
    // Arranged grid: default size, then a free slot. A saved place is not trusted here — another
    // tile may have been packed into it since it was written.
    el.style.width = DEF_W + "px"; el.style.height = DEF_H + "px";
    return false;
  }
  const g = loadGeom()[sid];
  // A saved SIZE applies on its own: a tile that was only resized (never dragged) has a record
  // with width/height but no left/top, and that size used to be ignored on restore.
  if (g && g.width) el.style.width = g.width + "px";
  if (g && g.height) el.style.height = g.height + "px";
  if (g && g.left != null) {
    el.style.left = g.left + "px"; el.style.top = g.top + "px";
    return true;
  }
  return false;
}
// The first free slot for the current zoom, in creation order, saved so a reload keeps it. (This
// was a fixed 2-column cascade counted from tiles.size, which landed on an existing tile once one
// had closed.)
function placeInFreeSlots(pending) {
  const skip = new Set(pending.map(([, el]) => el));
  for (const [sid, el] of pending) {
    skip.delete(el);
    const { left, top } = freeSlot(el, skip);
    el.style.left = left + "px"; el.style.top = top + "px";
    saveGeom(sid, { left, top });
  }
}

// The operator moved or resized a tile by hand: their layout wins from now on.
function noteUserMove(el, ox, oy) {
  if (el.offsetLeft !== ox || el.offsetTop !== oy) setLayoutMode("manual");
}
function noteUserResize(el) {
  // Only the browser's corner grabber writes a size other than DEF into the inline style while
  // in auto mode (arrange and placeTile always write exactly DEF_W/DEF_H).
  if (layoutMode === "auto" && (el.style.width !== DEF_W + "px" || el.style.height !== DEF_H + "px")) {
    setLayoutMode("manual");
  }
}

// A header press becomes a drag only after DRAG_SLOP_PX SCREEN pixels. Zoomed out, one screen
// pixel is several CSS px (25%: 4), so the slop is scaled; innerWidth/outerWidth is the zoom-out
// factor (CSS px per screen px), never below 1.
const DRAG_SLOP_PX = 4;
function dragSlopCss() {
  const r = window.innerWidth > 0 && window.outerWidth > 0 ? window.innerWidth / window.outerWidth : 1;
  return DRAG_SLOP_PX * Math.max(1, r);
}

function enableDrag(el, sid) {
  const hd = el.querySelector(".hd");
  hd.addEventListener("mousedown", (ev) => {
    if (ev.button !== 0 || ev.target.closest("button")) return;   // left-drag only; not header buttons
    ev.preventDefault();
    bringToFront(el);
    const startX = ev.clientX, startY = ev.clientY, ox = el.offsetLeft, oy = el.offsetTop;
    const slop = dragSlopCss();
    let moved = false;
    el.classList.add("dragging");
    function mv(e) {
      const dx = e.clientX - startX, dy = e.clientY - startY;
      if (!moved && Math.abs(dx) < slop && Math.abs(dy) < slop) return;   // still a click
      moved = true;
      el.style.left = Math.max(0, ox + dx) + "px";
      el.style.top = Math.max(0, oy + dy) + "px";
    }
    function up() {
      document.removeEventListener("mousemove", mv);
      document.removeEventListener("mouseup", up);
      el.classList.remove("dragging");
      if (!moved) return;           // a header click (even a shaky one) moves and saves nothing
      noteUserMove(el, ox, oy);     // manual FIRST, so a tab in auto stops before this save lands
      saveGeom(sid, { left: el.offsetLeft, top: el.offsetTop });
    }
    document.addEventListener("mousemove", mv);
    document.addEventListener("mouseup", up);
  });
}

const $ = (s) => document.querySelector(s);
// ID badge: EVERY terminal gets a visible id — its pane_id (== addr), the same value the
// main Current Live Sessions page shows in its terminal list (tr-addr). When the terminal is
// also the live pane of a PAIR, /api/terminals tags it with session_id + goal; we append
// "↔ <goal>" so it's clearly the pair you also see on the Current Live Sessions page.
// The panel NUMBER badge (.num) is now the visible identifier, so we no longer show the
// bare #hash pane-id. The chip only appears when a tile is a real PAIR — then it carries the
// pair's goal (the meaningful info you also see on the Current Live Sessions page).
// KIND badge: the pane's agent kind (claude / codex / wavefront / shell). The wavefront soldier — our
// own clean-provenance local-LLM harness — gets a small horned-mask glyph + a `kind-wavefront` class
// so the grid CSS can give it the brand's GOLD accent (it is no longer the generic "shell").
// The visible LABEL stays the model name (the .name span); this only styles the kind tag.
// A HERMES pane's tag is what it really runs — /api/terminals' pane_tag, e.g.
// "hermes · LOCAL LLM · strata-qwen38" (or "… · loading <model>…" while llmr swaps) — so a local
// Hermes is never mistaken for a cloud agent; `kind-local` gives the LOCAL LLM tag its accent.
const KIND_GLYPH = { wavefront: "◆ " };
function setKind(el, s) {
  const k = el && el.querySelector(".kind");
  if (!k) return;
  const kind = (s && (s.agent_kind || s.command)) ? String(s.agent_kind || s.command) : "";
  const exited = s && !s.alive ? " · exited" : "";
  const tag = (s && s.pane_tag) ? String(s.pane_tag) : "";
  const pm = (s && s.pane_model) || {};
  k.textContent = (KIND_GLYPH[kind] || "") + (tag || kind) + exited;
  k.title = tag ? (pm.title ? tag + "\n" + pm.title : tag) : "";
  // Toggle a per-kind class so only wavefront gets the gold accent; claude/codex/shell untouched.
  k.classList.toggle("kind-wavefront", kind === "wavefront");
  k.classList.toggle("kind-local", !!(tag && pm.local));
  if (el.classList) el.classList.toggle("is-wavefront", kind === "wavefront");
}
function idLabel(s) {
  if (!s || !s.pane_id || !s.session_id) return "";
  const g = s.goal ? String(s.goal) : "";
  return g ? `↔ "${g.length > 36 ? g.slice(0, 36) + "…" : g}"` : "↔ pair";
}
function setPair(el, s) {
  const p = el && el.querySelector(".pair");
  if (!p) return;
  p.textContent = idLabel(s);
  p.classList.toggle("is-pair", !!(s && s.session_id));   // accent only when it's a real pair
  const lines = ["terminal " + (s ? s.pane_id : "")];
  if (s && s.session_id) lines.push("pair " + s.session_id + (s.goal ? " — " + s.goal : ""));
  p.title = lines.join("\n");
}
// CREW badge: a pane's 1-based position in its crew order + role, e.g. "C2·coder". Empty (hidden
// via :empty) for non-crew panes. This is the SECOND number — the panel #num is global+gap-free;
// this one is the crew-order number that matches the crew page / the agents' own role table.
function setCrew(el, s) {
  const c = el && el.querySelector(".crew");
  if (!c) return;
  c.textContent = (s && s.crew_pos) ? ("C" + s.crew_pos + (s.crew_role ? "·" + s.crew_role : "")) : "";
  c.title = (s && s.crew_pos)
    ? ("crew member " + s.crew_pos + " of " + (s.crew_total || "?") +
       (s.crew_role ? " — " + s.crew_role : "") + (s.crew_id ? "\n" + s.crew_id : ""))
    : "";
}
// FLOW-OWNER badge: owner label + that owner's chart role ("Train CO", later "Foundry AR").
// Both words arrive in the row; this renderer deliberately knows no owner vocabulary. Empty via
// :empty for ordinary/crew panes. Position, run state, run id, and card stay in the tooltip.
function setTrain(el, s) {
  const t = el && el.querySelector(".train");
  if (!t) return;
  const owner = (s && s.train_owner) ? String(s.train_owner) : "";
  const role = (s && s.train_role) ? String(s.train_role) : "";
  t.textContent = owner && role ? owner + " " + role : "";
  const first = owner && role
    ? (owner.toLowerCase() + " role " + role + " — " + (s.train_pos || "?") +
       " of " + (s.train_total || "?") + (s.train_status ? " · " + s.train_status : ""))
    : "";
  t.title = first + (first && s.train_run_id ? "\n" + s.train_run_id : "") +
    (first && s.train_card ? "\n" + s.train_card : "");
}

function clientPaneGrid(raw) {
  const v = raw && typeof raw === "object" ? raw : {};
  const boundedInt = (name, lo, hi) => {
    const n = Number(v[name]);
    return Number.isInteger(n) && n >= lo && n <= hi ? n : PANE_GRID_DEFAULTS[name];
  };
  return {
    max_live: boundedInt("max_live", 1, 24),
    scrollback: boundedInt("scrollback", 500, 20000),
    detached_render: (v.detached_render === "blank" || v.detached_render === "snapshot")
      ? v.detached_render : PANE_GRID_DEFAULTS.detached_render,
    attach_margin_px: boundedInt("attach_margin_px", 0, 2000),
    repaint_ms: boundedInt("repaint_ms", 100, 5000),
  };
}

function applyPaneGrid(raw) {
  const next = clientPaneGrid(raw);
  const old = paneGrid;
  paneGrid = next;   // apply BEFORE reconcile/makeTile so construction sees the delivered scrollback

  if (old.scrollback !== next.scrollback) {
    for (const t of tiles.values()) {
      try { t.term.options.scrollback = next.scrollback; } catch (e) {}
    }
  }
  if (old.attach_margin_px !== next.attach_margin_px) rebuildIntersectionObserver();
  if (old.repaint_ms !== next.repaint_ms) armRepaintTimer();
  if (old.detached_render !== next.detached_render) {
    for (const t of tiles.values()) {
      if (!t.attached) paintDetached(t); else hideDetached(t);
    }
  }
  if (old.max_live !== next.max_live) manageAttachments();
}

function detachedPaneIds() {
  if (paneGrid.detached_render !== "snapshot") return [];
  return [...tiles.entries()].filter((entry) => !entry[1].attached).map((entry) => entry[0]).sort();
}

let snapshotBatchTimer = null;
let lastDetachedRequest = "";
function scheduleSnapshotBatch() {
  const key = detachedPaneIds().join(",");
  if (key === lastDetachedRequest || snapshotBatchTimer) return;
  snapshotBatchTimer = setTimeout(() => {
    snapshotBatchTimer = null;
    poll();   // newly classified detached panes must not wait for the unrelated cadence timer
  }, 80);
}

function applyScreenTails(frames) {
  if (!frames || typeof frames !== "object") return;
  for (const [sid, text] of Object.entries(frames)) {
    const t = tiles.get(sid);
    if (!t) continue;
    t.snapshotText = typeof text === "string" ? text : "";
    if (!t.attached) paintDetached(t);
  }
}

async function poll() {
  let sessions = [], payload = {};
  const requested = detachedPaneIds();
  lastDetachedRequest = requested.join(",");
  const url = requested.length
    ? "/api/terminals?detached=" + encodeURIComponent(lastDetachedRequest)
    : "/api/terminals";
  try { payload = await (await fetch(url)).json(); sessions = payload.terminals || []; $("#status").textContent = ""; }
  catch (e) { $("#status").textContent = "· observatory unreachable"; return; }
  const live = sessions.filter((s) => s.alive);
  const ht = $("#h-terms"); if (ht) ht.textContent = sessions.length;
  const hl = $("#h-live");  if (hl) hl.textContent = live.length;
  lastLiveCount = live.length;   // drives the adaptive poll cadence below
  applyPaneGrid(payload.pane_grid);
  reconcile(sessions);
  applyScreenTails(payload.screen_tail);
  scheduleSnapshotBatch();
}

function reconcile(sessions) {
  const grid = $("#grid");
  const seen = new Set();
  const empty = grid.querySelector(".empty");
  if (sessions.length && empty) empty.remove();

  let created = false;
  const unplaced = [];
  for (const s of sessions) {
    seen.add(s.pane_id);
    let t = tiles.get(s.pane_id);
    if (!t) {
      t = makeTile(s); created = true;
      if (t.needsSlot) unplaced.push([s.pane_id, t.el]);
      delete t.needsSlot;
    }
    // update header state
    t.alive = !!s.alive;
    // NATIVE geometry = the SPAWN size (a server constant), which is what ws.py restores the
    // PTY to on every detach and therefore what a re-attach's replay bytes were written for.
    // attach() resizes the buffer back to this before each attach's settling window, since a
    // re-attach's term buffer is still sized from the LAST time it was viewed, not native.
    //
    // Do NOT read this off pane_width/pane_height. Those are the pane's LIVE size, and a
    // viewed tile shrinks the real PTY to its own box — so every poll that landed while this
    // tile was attached overwrote "native = 300" with "native = 122". The stale value then
    // sized the re-attach buffer, the 300-col replay wrapped early inside it, and every
    // cursor move afterwards hit the wrong row: text painted over text. Claude showed it
    // worst because it renders INLINE — it only redraws its bottom region, so mis-wrapped
    // scrollback stays broken, where an alt-screen app repaints whole on the next SIGWINCH.
    //
    // pane_spawn_* is the server constant and is always right. The `!t.attached` fallback
    // keeps this correct against an obs that predates that field: a DETACHED pane has
    // already been restored to spawn geometry, so its live size IS native — it is only the
    // polls during attachment that lie. Both paths agree; the constant is just immune to a
    // second viewer shrinking the same pane in another tab.
    const nCols = s.pane_spawn_width || (t.attached ? 0 : s.pane_width);
    const nRows = s.pane_spawn_height || (t.attached ? 0 : s.pane_height);
    if (nCols) t.nativeCols = nCols;
    if (nRows) t.nativeRows = nRows;
    t.el.querySelector(".dot").className = "dot " + (s.alive ? "alive" : "dead");
    t.el.querySelector(".name").textContent = s.session || s.command || s.pane_id;
    setKind(t.el, s);   // refresh the kind tag (wavefront gets its glyph + gold accent)
    setPair(t.el, s);   // refresh the pair badge (session_id/goal can change as the board updates)
    setCrew(t.el, s);   // refresh the crew-order badge (Cn·role) — empty for non-crew panes
    setTrain(t.el, s);  // refresh the flow-owner badge (e.g. Train CO) — empty otherwise
  }
  // remove tiles whose session is gone
  for (const [sid, t] of tiles) {
    if (!seen.has(sid)) { disposeTile(sid); }
  }
  placeInFreeSlots(unplaced);   // after every saved place of this poll exists, and after closes
  // Free + COMPACT pane numbers from the live set. The Terminal page has no app.js, so without this
  // its numbers would only free on an explicit Kill (never compact) and drift into gaps like "no #1".
  if (window.PaneNum) window.PaneNum.reap(seen);
  renumber();   // 1-based panel numbers in tile order (same order Arrange packs them)
  // Auto layout: the first poll after a load packs in panel order for the CURRENT zoom (the saved
  // places may be from another zoom or window). Later new tiles already took a free slot, and a
  // closed tile leaves its gap: nothing moves under the operator until the zoom changes.
  if (created) reflowForWidth();
  // enforce lazy-attach + cap
  manageAttachments();
  if (!tiles.size && !grid.querySelector(".empty")) {
    grid.innerHTML = '<div class="empty">no live sessions — spawn one ↑</div>';
  }
}

function makeTile(s) {
  const el = document.createElement("div");
  el.className = "tile";
  el.innerHTML =
    `<div class="hd"><span class="num"></span><span class="dot ${s.alive ? "alive" : "dead"}"></span>
       <span class="name" title="${esc((s.session || s.command || "") + " — terminal " + (s.pane_id || ""))}">${esc(s.session || s.command || s.pane_id)}</span>
       <span class="kind"></span>
       <span class="sid" title="ptyd session id">${esc(s.pane_id || "")}</span>
       <span class="crew"></span>
       <span class="train"></span>
       <span class="pair"></span>
       <span class="spacer"></span>
       <button data-act="scroll" title="Readable scrollback (reconstructed server-side; opens a tab)">Scroll</button>
       <button data-act="esc" title="Send Escape">STOP</button>
       <button data-act="stop" title="Server-gated Ctrl-C">^C</button>
       <button data-act="kill" class="danger" title="Kill session">Kill</button>
     </div>
     <div class="term"></div>`;
  $("#grid").appendChild(el);
  setKind(el, s);   // initial kind tag (wavefront glyph + gold accent) before the first reconcile pass
  // Start the buffer at the pane's CURRENT native geometry (300x300 for a fresh spawn), not
  // xterm's 80x24 default. ptyd's on-attach replay is raw historical bytes written by the app
  // for ITS geometry at write time (a full-canvas inline app like grok paints every row with an
  // absolute cursor move + a fill sized for its OWN width). If the client buffer is already
  // narrower than that when the replay lands, each fill auto-wraps and the next absolute
  // cursor move lands on the wrong physical row — the garbled/overlapping fragments the tile
  // resize was built to fix. Attaching at native width first (see `settling` below) avoids it.
  const term = new Terminal({
    fontFamily: 'ui-monospace,"JetBrains Mono",Menlo,Consolas,monospace',
    fontSize: 12, cursorBlink: true, scrollback: paneGrid.scrollback, convertEol: false,
    cols: s.pane_spawn_width || s.pane_width || 80,
    rows: s.pane_spawn_height || s.pane_height || 24,
    theme: { background: "#0b0e14", foreground: "#cdd6f4", cursor: "#7aa2f7" },
  });
  // Stop xterm generating the OSC 10/11/12 colour reply in the first place (a custom handler returning
  // true preempts xterm's built-in colour-report handler), so nothing gets echoed into the agent's stdin.
  [10, 11, 12].forEach((n) => { try { term.parser.registerOscHandler(n, () => true); } catch (e) {} });
  // Same for the device-attributes queries (`CSI c`, `CSI > c`, `CSI = c`): handled = no reply typed into the pane.
  [{ final: "c" }, { prefix: ">", final: "c" }, { prefix: "=", final: "c" }].forEach((id) => {
    try { term.parser.registerCsiHandler(id, () => true); } catch (e) {}
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  const termBox = el.querySelector(".term");
  term.open(termBox);
  const detachedFrame = document.createElement("div");
  detachedFrame.className = "detached-frame";
  detachedFrame.hidden = true;
  detachedFrame.innerHTML = '<pre></pre><span class="detached-marker">paused — not streaming</span>';
  termBox.appendChild(detachedFrame);   // static DOM only: no second xterm/canvas/WebSocket
  term.onData((d) => {
    const t = tiles.get(s.pane_id);
    if (!t || !t.ws || t.ws.readyState !== 1) return;
    // defence-in-depth: never forward a colour or device-attributes reply to the agent
    const clean = d.replace(OSC_COLOR_REPLY, "").replace(TERM_ID_REPLY, "");
    if (clean) t.ws.send(enc.encode(clean));
  });
  el.addEventListener("mousedown", () => { term.focus(); bringToFront(el);
    document.querySelectorAll(".tile").forEach((x) => x.classList.remove("focus")); el.classList.add("focus"); });
  el.querySelectorAll(".hd button").forEach((b) =>
    b.addEventListener("click", (ev) => { ev.stopPropagation(); tileAction(s.pane_id, b.dataset.act); }));
  const t = { el, term, fit, ws: null, attached: false, lastCols: 0, lastRows: 0, alive: s.alive,
              settling: true, detachedFrame, snapshotText: "", dirty: false, lastDirtyAt: 0 };
  tiles.set(s.pane_id, t);
  // floating-window behaviour: restore/cascade position, header-drag, corner-resize -> reflow
  t.needsSlot = !placeTile(el, s.pane_id);
  enableDrag(el, s.pane_id);
  let roSaved = false;
  t.ro = new ResizeObserver(() => {
    safeFit(t);                                   // reflow xterm to the new box (cols/rows + POST resize)
    // never save a detached / zero-size box: removing a tile fires one last 0x0 observation,
    // which used to overwrite the tile's real saved size
    if (roSaved && el.isConnected && el.offsetWidth > 0 && el.offsetHeight > 0) {
      saveGeom(s.pane_id, { width: el.offsetWidth, height: el.offsetHeight });
      noteUserResize(el);
    }
    roSaved = true;                               // skip the initial observe fire (it's just the default size)
  });
  t.ro.observe(el);
  io.observe(el);
  paintDetached(t);
  return t;
}

// lazy-attach: attach visible tiles up to the operator cap; detach offscreen.
const visible = new Set();
function onIntersections(entries) {
  for (const e of entries) {
    const sid = sidOf(e.target);
    if (!sid) continue;
    if (e.isIntersecting) visible.add(sid); else visible.delete(sid);
  }
  manageAttachments();
  scheduleSnapshotBatch();
}

function makeIntersectionObserver() {
  return new IntersectionObserver(onIntersections, { rootMargin: paneGrid.attach_margin_px + "px" });
}

let io = makeIntersectionObserver();
function rebuildIntersectionObserver() {
  try { io.disconnect(); } catch (e) {}
  // Keep the prior classifications until the replacement observer reports. Clearing here would
  // detach every healthy visible socket for one event-loop turn when margin + cap arrive together.
  io = makeIntersectionObserver();
  for (const t of tiles.values()) io.observe(t.el);
}

function manageAttachments() {
  let liveCount = 0;
  for (const t of tiles.values()) if (t.attached) liveCount++;
  // detach offscreen first
  for (const [sid, t] of tiles) {
    if (t.attached && !visible.has(sid)) { detach(sid); liveCount--; }
  }
  // If the operator lowers the cap while more visible tiles are already attached, evict the
  // least-recently-dirty first. lastDirtyAt is a monotonic byte-arrival sequence (the repaint
  // timer clears only the boolean), and Map insertion order is the stable tile-order tie-break.
  if (liveCount > paneGrid.max_live) {
    const victims = [...tiles.entries()]
      .filter((entry) => entry[1].attached)
      .sort((a, b) => a[1].lastDirtyAt - b[1].lastDirtyAt);
    for (const [sid] of victims) {
      if (liveCount <= paneGrid.max_live) break;
      detach(sid); liveCount--;
    }
  }
  // attach visible up to the cap
  for (const [sid, t] of tiles) {
    if (liveCount >= paneGrid.max_live) break;
    if (!t.attached && visible.has(sid) && t.alive && !attachBackedOff(t)) { attach(sid); liveCount++; }
  }
  scheduleSnapshotBatch();
}

// RECONNECT BACKOFF (PTY-02). A tile whose attach keeps failing used to be re-attached ~10x/s:
// reconcile() rewrites t.alive from /api/terminals every poll, and detach()/onclose schedule an
// 80 ms poll that went straight back into attach(). Each failed or short-lived socket now pushes
// the tile's next attach out (1 s, 2 s, 4 s … capped at 30 s); a socket that stays open
// ATTACH_STABLE_MS clears the record.
const ATTACH_BACKOFF_MAX_MS = 30000;
const ATTACH_STABLE_MS = 3000;
function noteAttachFailure(t) {
  t.attachFails = (t.attachFails || 0) + 1;
  t.attachRetryAt = Date.now() + Math.min(ATTACH_BACKOFF_MAX_MS, 1000 * 2 ** (t.attachFails - 1));
}
function attachBackedOff(t) {
  return !!t.attachRetryAt && Date.now() < t.attachRetryAt;
}

function attach(sid) {
  const t = tiles.get(sid);
  if (!t || t.attached) return;
  t.attached = true;
  hideDetached(t);
  t.settling = true;   // hold at native geometry until the on-attach replay has landed (below)
  // A RE-attach's buffer is still sized from the last time this tile was viewed (e.g. 122x47),
  // not native — and ws.py always restores the PTY to native on detach, so the replay this
  // attach is about to receive is native-geometry bytes again. Match the buffer to it.
  try { t.term.resize(t.nativeCols || t.term.cols, t.nativeRows || t.term.rows); } catch (e) {}
  // RE-attach only: wipe the STALE FRAME before the replay lands. A detached tile keeps its last
  // painted screen on the canvas, and ptyd replays the byte-ring TAIL — incremental updates for an
  // alt-screen app, not a full screen — so those fragments used to land ON TOP of the old frame and
  // the tile showed both at once: the same tool line twice, blocks out of order (grok is the worst
  // case; it repaints every row with an absolute cursor move). Clearing first means the fragments
  // land on a blank grid, and nudgeRepaint's SIGWINCH pair then draws the real current screen. Not
  // done on a FIRST attach — the terminal is already empty there, and reset() would be pure churn.
  if (t.everAttached) { try { t.term.reset(); } catch (e) {} }
  t.everAttached = true;
  // The server is back at native too (ws.py's detach restore) — forget the last-sent size so
  // the post-settling safeFit() below unconditionally re-sends the fit-down instead of seeing
  // "unchanged" against a stale value from before this pane was last detached.
  t.lastCols = 0; t.lastRows = 0;
  const ws = new WebSocket(`ws://${location.host}/ws/${sid}`);
  ws.binaryType = "arraybuffer";
  t.ws = ws;
  // Hold the fit-down: ptyd's on-attach replay arrives right after `onopen` and is raw bytes
  // written for the pane's NATIVE geometry (term was opened at that same size above) — fitting
  // to the (smaller) tile immediately, before the replay lands, is what causes the garbling this
  // delay exists to avoid. 400ms is comfortably past a local replay's arrival; nudgeRepaint's own
  // safeFit() then does the real fit-to-tile + the alt-screen repaint nudge in one step.
  ws.onopen = () => {
    setTimeout(() => { t.settling = false; nudgeRepaint(t); }, 400);
    // stayed up long enough to count as a real connection -> forget earlier failures
    setTimeout(() => { if (t.ws === ws) { t.attachFails = 0; t.attachRetryAt = 0; } }, ATTACH_STABLE_MS);
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data === "string") {
      try {
        const m = JSON.parse(ev.data);
        // The session is GONE (closed or its process exited): clear t.alive and detach so
        // manageAttachments() — which re-attaches any visible tile with t.alive — never reconnects a
        // vanished sid. Without this a closed pane got re-attached every poll tick, the server
        // rejected each with "no such session", and the reconnect STORM pegged obs (2026-07-21).
        if (m.type === "exit" || (m.type === "error" && /no such session/i.test(m.error || ""))) {
          t.alive = false; noteAttachFailure(t); detach(sid); return;
        }
        if (m.type === "error") return;   // a TRANSIENT attach error — keep the tile, allow a later retry
      }
      catch (e) { t.term.write(ev.data); markDirty(t); }
    } else { t.term.write(new Uint8Array(ev.data)); markDirty(t); }
  };
  ws.onclose = () => {
    if (t.ws === ws) {
      // an UNEXPECTED close (we did not detach it): a failed or dropped attach -> back off
      noteAttachFailure(t);
      t.ws = null; t.attached = false; paintDetached(t); scheduleSnapshotBatch();
    }
  };
}

function markDirty(t) {
  t.dirty = true;
  t.lastDirtyAt = ++dirtySequence;
}

function hideDetached(t) {
  if (!t || !t.detachedFrame) return;
  t.detachedFrame.hidden = true;
  const box = t.el.querySelector(".term");
  if (box) box.classList.remove("show-detached");
}

function blankDetached(t) {
  if (!t || !t.detachedFrame) return;
  t.detachedFrame.hidden = true;
  const box = t.el.querySelector(".term");
  if (box) box.classList.add("show-detached");   // conceal the retained canvas; box background stays blank
}

function paintDetached(t) {
  if (!t || !t.detachedFrame) return;
  if (paneGrid.detached_render !== "snapshot") { blankDetached(t); return; }
  const pre = t.detachedFrame.querySelector("pre");
  if (pre) pre.textContent = t.snapshotText || "";
  t.detachedFrame.hidden = false;
  const box = t.el.querySelector(".term");
  if (box) box.classList.add("show-detached");
}

function detach(sid) {
  const t = tiles.get(sid);
  if (!t || !t.attached) return;
  try { if (t.ws) t.ws.close(); } catch (e) {}
  t.ws = null; t.attached = false;
  paintDetached(t);
  scheduleSnapshotBatch();
}

function disposeTile(sid) {
  const t = tiles.get(sid);
  if (!t) return;
  try { if (t.ws) t.ws.close(); } catch (e) {}
  try { io.unobserve(t.el); } catch (e) {}
  try { if (t.ro) t.ro.disconnect(); } catch (e) {}   // before remove(): no 0x0 save on the way out
  try { t.term.dispose(); } catch (e) {}     // dispose hard — frees the renderer + listeners
  try { t.el.remove(); } catch (e) {}
  tiles.delete(sid);
  visible.delete(sid);
  freeNum(sid);   // release this pane's number so a future pane can reuse it
}

// Force an alt-screen TUI (grok/codex/claude/…) to REPAINT on a fresh attach. ptyd replays only the
// byte-ring tail, which for an alt-screen app is incremental updates — not a full screen — so xterm
// shows a black/fragmented pane until a SIGWINCH. This is the programmatic equivalent of dragging
// the corner: resize the PTY by one row and straight back, which fires two SIGWINCHs and makes the
// app redraw its whole screen. One-shot, guarded; the size ends exactly where safeFit left it.
function nudgeRepaint(t) {
  if (!t || !t.ws || t.ws.readyState !== 1) return;
  // Refit first so we nudge around the SETTLED size (the 900x700 tile lays out after onopen). Using
  // a stale (pre-layout) size would nudge to the wrong geometry and the app would repaint blank.
  safeFit(t);
  const c = t.term.cols, r = t.term.rows;
  if (!c || !r) return;
  try {
    t.ws.send(JSON.stringify({ t: "r", cols: c, rows: Math.max(1, r - 1) }));
    setTimeout(() => {
      if (t.ws && t.ws.readyState === 1) {
        t.ws.send(JSON.stringify({ t: "r", cols: c, rows: r }));   // back to the real size -> SIGWINCH -> full repaint
        t.lastCols = c; t.lastRows = r;
      }
    }, 160);   // give the app time to process the first SIGWINCH before the second
  } catch (e) {}
}

// guard fit(): skip hidden / zero-size; only POST resize when dims actually change.
function safeFit(t) {
  if (t.settling) return;   // fresh attach still holding at native geometry — see attach()
  const box = t.el.querySelector(".term");
  if (!box || box.offsetParent === null || box.clientWidth < 5 || box.clientHeight < 5) return;
  try { t.fit.fit(); } catch (e) { return; }
  if ((t.term.cols !== t.lastCols || t.term.rows !== t.lastRows) && t.ws && t.ws.readyState === 1) {
    t.lastCols = t.term.cols; t.lastRows = t.term.rows;
    t.ws.send(JSON.stringify({ t: "r", cols: t.term.cols, rows: t.term.rows }));
  }
}

window.addEventListener("resize", () => { for (const t of tiles.values()) if (t.attached) safeFit(t); });

// STALE-TILE PAINT (2026-07-28). Bytes kept arriving on an attached tile's WS and reached the
// buffer, but the pixels only landed when something poked the renderer — a mouse-over, a scroll, a
// drag — so a working pane looked frozen and then jumped several screens at once. Reported live on
// the grok coder tile; grok is the worst case because it repaints the full canvas every turn.
// Each write marks its tile dirty; this timer forces the paint for the tiles that actually received
// data and clears the flag. Bounded by paneGrid.max_live and a no-op on a quiet grid, so it costs nothing
// when nothing is happening — which is the property the renderer budget in §10.1 cares about.
let repaintTimer = null;
function armRepaintTimer() {
  if (repaintTimer) clearInterval(repaintTimer);
  repaintTimer = setInterval(() => {
    for (const t of tiles.values()) {
      if (!t.attached || !t.dirty) continue;
      t.dirty = false;
      try { t.term.refresh(0, Math.max(0, t.term.rows - 1)); } catch (e) {}
    }
  }, paneGrid.repaint_ms);
}
armRepaintTimer();

async function tileAction(sid, act) {
  if (act === "scroll") {
    window.open(`/api/pane/${encodeURIComponent(sid)}/scrollback?fmt=html`, "_blank");
    return;
  }
  if (act === "esc") {
    const t = tiles.get(sid);
    if (t && t.ws && t.ws.readyState === 1) t.ws.send(enc.encode("\x1b"));
    return;
  }
  if (act === "stop") { await fetch(`/api/pane/${encodeURIComponent(sid)}/stop`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ pane_id: sid, hard: true }) }); return; }
  if (act === "kill") {
    if (!confirm("Kill this session?")) return;
    await fetch(`/api/pane/${encodeURIComponent(sid)}/close`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ pane_id: sid }) });
    setTimeout(poll, 300);
  }
}

let spawning = false;
async function spawn(agent) {
  if (spawning) return;            // guard against a rapid double-fire
  spawning = true;
  try {
    const r = await fetch("/api/terminal/new", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ agent }) });
    const j = await r.json();
    if (!j.ok) { alert("spawn failed: " + (j.error || r.status)); return; }
    setTimeout(poll, 300);
  } finally {
    spawning = false;
  }
}

function sidOf(el) { for (const [sid, t] of tiles) if (t.el === el) return sid; return null; }
// escapes for text AND double/single-quoted attributes (makeTile puts it inside title="…")
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }

// Spawn buttons respond to MOUSE CLICKS ONLY. A focused button is otherwise activated
// by Enter/Space, which the user hits to confirm the agent's TUI prompt — that was
// re-firing the button and spawning extra agents. Guards: ignore keyboard-synthesized
// clicks (event.detail === 0), swallow Enter/Space keydown on the button, and blur after.
document.querySelectorAll(".spawn button[data-agent]").forEach((b) => {
  b.addEventListener("click", (ev) => {
    if (ev.detail === 0) return;          // keyboard activation -> ignore (mouse only)
    b.blur();                             // drop focus so the next Enter goes to a terminal
    spawn(b.dataset.agent);
  });
  b.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") ev.preventDefault();
  });
});

// Arrange button: tidy all tiles back to the default small grid, top-left first, and turn on
// follow-the-zoom (see FOLLOW THE ZOOM above). Lit while the grid is following the zoom.
const arrangeBtn = document.querySelector(".arrange-tiles");
if (arrangeBtn) arrangeBtn.addEventListener("click", () => { arrangeBtn.blur(); arrangeTiles(); });
paintLayoutMode();
// Another tab switched the mode (Arrange there, or a drag/resize there): follow it, write nothing.
window.addEventListener("storage", (ev) => {
  if (ev.key !== LAYOUT_KEY || (ev.newValue !== "auto" && ev.newValue !== "manual")) return;
  if (ev.newValue === layoutMode) return;
  layoutMode = ev.newValue;
  arrangedCols = 0;
  paintLayoutMode();
  reflowForWidth();   // auto: pack for THIS tab's width; manual: no-op
});

// Zoom and window width both change the grid's CSS width. Observe the grid itself (also catches a
// width change that is not a window resize) and pack once the change settles: a Ctrl/Cmd-scroll
// zoom fires a burst of sizes, and each pack moves every tile.
let reflowTimer = null;
const gridEl = document.querySelector("#grid");
if (gridEl) {
  new ResizeObserver(() => {
    if (reflowTimer) clearTimeout(reflowTimer);
    reflowTimer = setTimeout(() => { reflowTimer = null; reflowForWidth(); }, 150);
  }).observe(gridEl);
}

// ---- adaptive poll cadence (idle-CPU nro 2) --------------------------------
// LIVE panes + a visible tab -> the original fast cadence, unchanged (a live pane must stay
// exactly as responsive as before). Tab hidden -> a slow heartbeat (nobody is watching). Tab
// visible but ZERO live panes -> a slower cadence (nothing to be responsive TO). Either the tab
// becoming visible again, or a poll that finds a live pane where there was none, snaps back to
// fast on its VERY NEXT poll — a departing crew's first pane must appear promptly, and a hidden
// tab that resumes must not itself trigger the reconnect storm the ws.py fix (9d91401) guards:
// reconcile() still runs on every poll, heartbeat or fast, so t.alive keeps getting cleared for
// any session that closed while the tab was hidden.
const POLL_FAST_MS = 2500;      // unchanged from before this card
const POLL_SLOW_MS = 12000;     // visible, but zero live panes
const POLL_HIDDEN_MS = 30000;   // tab hidden, regardless of live count
let lastLiveCount = 0;
let pollTimer = null;

function nextPollDelayMs() {
  if (document.hidden) return POLL_HIDDEN_MS;
  return lastLiveCount > 0 ? POLL_FAST_MS : POLL_SLOW_MS;
}

function schedulePoll() {
  if (pollTimer) clearTimeout(pollTimer);
  pollTimer = setTimeout(pollTick, nextPollDelayMs());
}

async function pollTick() {
  await poll();
  schedulePoll();
}

document.addEventListener("visibilitychange", () => {
  // Becoming visible fires an IMMEDIATE poll (the view must be current the instant you look),
  // then reschedules from its result. Becoming hidden just re-arms at the heartbeat cadence —
  // no need to fetch again right away.
  if (!document.hidden) pollTick();
  else schedulePoll();
});

// Read-only test/debug seam: production code never consults this object. It lets the regression
// harness drive the real policy functions without constructing browser canvases or sockets.
window.PtyGridTest = {
  tiles, visible, clientPaneGrid, applyPaneGrid, manageAttachments,
  applyScreenTails, detachedPaneIds,
  paneGrid: () => Object.assign({}, paneGrid),
  observer: () => io,
  repaintTimer: () => repaintTimer,
  arrangeTiles, reflowForWidth, gridCols, freeSlot, placeTile, placeInFreeSlots, noteUserMove,
  noteUserResize, dragSlopCss,
  layoutMode: () => layoutMode,
};

pollTick();

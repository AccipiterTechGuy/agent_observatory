/* pane_num.js — shared stable per-pane numbering (localStorage key "obs.pty.num").
 *
 * A pane keeps its 1-based number for as long as it lives; the lowest free number is
 * reused once a pane dies. SINGLE source of truth, used by the Terminal grid (pty_grid.js),
 * the Live list and the HoloChat picker (app.js) so a pane shows the SAME number everywhere.
 * Reads/writes localStorage on every call (not an in-memory cache) so two open pages/tabs
 * never diverge. (A sub-ms multi-tab assign/free race is possible but self-heals on the next
 * render — accepted trade-off vs. an in-memory cache that WOULD diverge across pages.)
 */
(function () {
  "use strict";
  var NUM_KEY = "obs.pty.num";
  function load() { try { return JSON.parse(localStorage.getItem(NUM_KEY) || "{}"); } catch (e) { return {}; } }
  function save(m) { try { localStorage.setItem(NUM_KEY, JSON.stringify(m)); } catch (e) {} }

  // Assign-if-missing: returns the pane's stable number (lowest free integer).
  function numFor(sid) {
    if (!sid) return null;
    var m = load();
    if (m[sid] == null) {
      var used = new Set(Object.values(m));
      var n = 1; while (used.has(n)) n++;
      m[sid] = n;
      save(m);
    }
    return m[sid];
  }
  // Read-only: the pane's number if it has one, else null (never assigns).
  function peek(sid) { var m = load(); return (sid && m[sid] != null) ? m[sid] : null; }
  // Release one dead pane's number so a future pane can reuse it.
  function freeNum(sid) { var m = load(); if (sid && m[sid] != null) { delete m[sid]; save(m); } }
  // Drop numbers for every pane NOT in `present` (a Set or array of live pane ids). This is
  // the comprehensive cleanup — any page that has the full live list calls it after a poll,
  // so numbers free even for panes that died while a page was closed.
  function reap(present) {
    var keep = (present instanceof Set) ? present : new Set(present || []);
    var m = load(); var changed = false;
    Object.keys(m).forEach(function (sid) { if (!keep.has(sid)) { delete m[sid]; changed = true; } });
    // COMPACT: renumber the survivors 1..N preserving their relative order, so a closed pane never
    // leaves a GAP — the grid / Live list / HoloChat picker always show contiguous numbers from #1.
    // (A pane's number only ever drops when a lower one closes; it never jumps around. The number is
    // display-only — picker option values are pane ids — so renumbering is purely cosmetic.)
    Object.keys(m).sort(function (a, b) { return m[a] - m[b]; })
      .forEach(function (sid, i) { if (m[sid] !== i + 1) { m[sid] = i + 1; changed = true; } });
    if (changed) save(m);
  }

  window.PaneNum = { numFor: numFor, peek: peek, freeNum: freeNum, reap: reap, KEY: NUM_KEY };
})();

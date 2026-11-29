// ✏ CREW ENGINE PROMPT BOXES (S1–S7, R8/R9) — the SHARED editor, mounted on TWO surfaces.
//
// The editable ROLE-INSTRUCTION body of every role SLOT of every crew preset. One store
// (crew/prompt_boxes/<preset>/<slot>.txt), one API (/api/crew/prompt_boxes), and — since card
// 3/12 — one implementation: the /crew page mounts it inside its "CREW engine prompt boxes"
// master collapser (crew.js), and Settings § "Crew boxes" mounts the same thing (settings.js).
// Editing a box in either place writes the same file, so the other surface shows it on its next
// load (every GET is cache:no-store — a stale box is a wrong briefing).
//
// These are the CREW engines' boxes, NOT the Crew Train's (/api/train/prompts): two features,
// two stores.
//
// EXPLICIT SAVE (this card) — the same trio the train's role prompts have:
//   [Save prompts]  per PRESET row — POSTs only the slots whose text CHANGED. Nothing else saves:
//                   typing and blurring a textarea now writes NOTHING. (It used to auto-save on
//                   `change`, which is how a stray keystroke silently wiped the S1 CO box on
//                   2026-07-14 — recovered only because the tree is git-tracked. No more.)
//   [clear]         per BOX — empties the TEXTAREA only. An empty box falls back to the engine's
//                   built-in default (that is the whole mechanism, and why the default is the
//                   textarea's placeholder) — but only once it is SAVED. Formerly, and wrongly,
//                   labelled "reset to default": it never restored anything, it cleared.
//   [Load defaults] per PRESET row — fills that preset's textareas from the read-only, operator-
//                   seeded mirror (crew/prompt_boxes_defaults/, served as each box's
//                   `seeded_default`). A client-side fill: it persists nothing until Save, and
//                   NOTHING in the app ever writes that mirror. Hidden for a preset with no seeds.
// An edited textarea is marked "unsaved" (box + preset row header, so a collapsed row still shows
// it) until Save lands — an operator must not be able to walk away from an edit thinking it stuck.
(function () {
  "use strict";

  var API = "/api/crew/prompt_boxes";
  var DEFAULT_MAX_CHARS = 8000;

  var CLEARED_MSG = "Cleared — an empty box falls back to the built-in default; click Save prompts to keep it";
  var LOADED_MSG = "Loaded defaults — click Save prompts to keep it";

  function esc(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;"); }
  // What "changed" means, on both sides: the store STRIPS a body on the way in, so a stray
  // trailing newline is not an edit and must not mark a box dirty (or get POSTed).
  function norm(v) { return String(v == null ? "" : v).trim(); }

  // Mount the editor into `opts.host`. Options:
  //   host      — the element the per-preset collapsers are rendered into (required)
  //   storeKey  — localStorage key holding {S1:1,…}, the collapsers this surface left open
  //   idPrefix  — id prefix for each preset's body (aria-controls target)
  // Returns { load, reload }: load() fetches once (for a lazily-opened panel), reload() always
  // refetches (so re-opening a surface picks up an edit made on the other one).
  function mount(opts) {
    opts = opts || {};
    var host = opts.host;
    if (!host) return null;
    var storeKey = opts.storeKey || "crew_prompt_boxes_presets";
    var idPrefix = opts.idPrefix || "cpb-preset";
    var loaded = false;
    var maxChars = DEFAULT_MAX_CHARS;
    var rows = {};        // preset code -> row state (boxes, buttons, status)
    // SCOPE: "active" = strictly the selected preset's row (the default on /crew); "all" = every
    // preset. The drawer snaps back to "active" whenever the Scenario Preset changes (crew.js).
    var scopeActive = false;
    var currentPreset = "";

    function openPresets() {
      try { return JSON.parse(localStorage.getItem(storeKey) || "{}") || {}; } catch (_) { return {}; }
    }
    function rememberPreset(code, open) {
      var m = openPresets();
      if (open) m[code] = 1; else delete m[code];
      try { localStorage.setItem(storeKey, JSON.stringify(m)); } catch (_) {}
    }
    function setStatus(node, text, bad) {
      if (!node) return;
      node.textContent = text || "";
      node.className = "cpb-status" + (bad ? " bad" : "");
    }

    // ---------------------------------------------------------------- preset scope (Focused / All)
    // Focused mode shows ONLY currentPreset's row and keeps it open; every other row is closed
    // (class removed) and hidden by CSS. All mode reveals every row. Both modes always mark the
    // active preset row, and only it.
    function scopeButtons() {
      return {
        active: document.getElementById("scope-btn-active"),
        all: document.getElementById("scope-btn-all"),
      };
    }
    function applyScope() {
      var host = opts.host;
      host.classList.toggle("scope-active", scopeActive);
      Object.keys(rows).forEach(function (code) {
        var row = rows[code];
        var isCurrent = code === currentPreset;
        row.wrap.classList.toggle("active-preset-row", isCurrent);
        if (scopeActive) row.setOpen(isCurrent);   // open the active row, close every other one
      });
      // Focused on a preset this drawer has NO row for: a one-line hint, never an empty
      // frame. The drawer covers every boxed preset (S1–S7, R8/R9). Only after a
      // SUCCESSFUL load — during the fetch (rows empty) or a failed load, no false "no boxes".
      var missing = loaded && scopeActive && currentPreset && !rows[currentPreset];
      var hint = host.querySelector(".cpb-norow");
      if (missing) {
        if (!hint) {
          hint = document.createElement("div");
          hint.className = "cpb-norow hint";
          host.appendChild(hint);
        }
        hint.textContent = currentPreset + " has no prompt boxes in this drawer";
      } else if (hint) {
        hint.remove();
      }
      var b = scopeButtons();
      if (b.active) b.active.classList.toggle("active", scopeActive);
      if (b.all) b.all.classList.toggle("active", !scopeActive);
    }
    // The /crew page drives this: setScope(<preset>, true) on preset change and drawer open,
    // setScope(<preset>, false) when the operator clicks "All Presets".
    function setScope(code, active) {
      currentPreset = String(code == null ? "" : code);
      scopeActive = !!active;
      applyScope();
    }

    // ---------------------------------------------------------------- dirty state (the guard)
    // A box is dirty when its textarea differs from `saved` — the body the API last told us is on
    // disk. Recomputed on every keystroke, so the hint is the truth, not a flag someone forgot to
    // clear.
    function boxDirty(box) { return norm(box.ta.value) !== norm(box.saved); }

    function refreshRow(row) {
      var dirty = 0;
      row.boxes.forEach(function (box) {
        var d = boxDirty(box);
        if (d) dirty += 1;
        box.wrap.classList.toggle("dirty", d);
        box.mark.hidden = !d;
      });
      row.wrap.classList.toggle("dirty", dirty > 0);
      row.mark.hidden = dirty === 0;
      row.saveBtn.disabled = dirty === 0;
      return dirty;
    }

    // ---------------------------------------------------------------------------- Save prompts
    // POSTs ONLY the changed slots of this preset (the endpoint is one-box-per-call, unchanged).
    // A cleared box posts "" — which is what removes the file, so the engine serves its built-in
    // body again. Boxes nobody touched are not rewritten at all.
    function save(row) {
      var changed = row.boxes.filter(boxDirty);
      if (!changed.length) { setStatus(row.status, "Nothing to save"); return Promise.resolve(); }
      row.saveBtn.disabled = true;
      setStatus(row.status, "Saving…");
      return Promise.all(changed.map(function (box) {
        var sent = box.ta.value;
        return fetch(API, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ preset: row.code, role: box.slot, body: sent }),
        })
          .then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (d) { return { r: r, d: d }; });
          })
          .then(function (res) {
            if (!res.r.ok || !res.d.ok) throw new Error((res.d && res.d.error) || "save failed");
            // `body` as STORED (stripped) — the new baseline, so the box stops reading as dirty.
            box.saved = typeof res.d.body === "string" ? res.d.body : sent;
            return res.d;
          });
      }))
        .then(function (results) {
          var cleared = results.filter(function (d) { return !norm(d.body); }).length;
          var n = results.length;
          var msg = "Saved " + n + " box" + (n === 1 ? "" : "es");
          if (cleared) msg += " (" + cleared + " cleared — the built-in default is served)";
          setStatus(row.status, msg);
        })
        .catch(function (e) { setStatus(row.status, e.message || "save failed", true); })
        .then(function () { refreshRow(row); });
    }

    // --------------------------------------------------------------------------- Load defaults
    // Fill from the seeded mirror. Client-side ONLY: the boxes go dirty and the operator still has
    // to press Save prompts. A slot the mirror has no seed for is emptied — the seed IS a snapshot
    // of the tree, and an empty box there means "the built-in default", same as everywhere else.
    function loadDefaults(row) {
      row.boxes.forEach(function (box) { box.ta.value = box.seeded || ""; });
      refreshRow(row);
      setStatus(row.status, LOADED_MSG);
    }

    function renderBox(row, b) {
      var wrap = document.createElement("div");
      wrap.className = "cpb-box";
      wrap.setAttribute("data-slot", b.slot);
      wrap.innerHTML =
        '<div class="cpb-box-head">' +
          '<span class="cpb-lbl"><span class="cpb-slot">' + esc(b.slot) + "</span> " + esc(b.title) + "</span>" +
          (b.served_when ? '<span class="cpb-when">' + esc(b.served_when) + "</span>" : "") +
          '<span class="cpb-mark" hidden>● unsaved</span>' +
          '<button type="button" class="cpb-clear" ' +
            'title="empty this box — once SAVED, the crew gets the built-in default briefing">clear</button>' +
        "</div>" +
        '<textarea class="cpb-text" spellcheck="false"></textarea>';
      // the head is single-line, so a long "served when" is cut: the whole text stays on hover
      var whenEl = wrap.querySelector(".cpb-when");
      if (whenEl) whenEl.title = b.served_when;
      var ta = wrap.querySelector(".cpb-text");
      ta.value = b.body || "";
      ta.maxLength = maxChars;
      ta.setAttribute("aria-label", row.code + " " + b.slot + " prompt box");
      // the placeholder IS the built-in default: an empty box is exactly what the engine renders
      // when no box is set, so the operator can always read what they are replacing / falling back to.
      ta.placeholder = b.default ? "built-in default: " + b.default : "(no built-in default)";

      var box = {
        slot: b.slot, ta: ta, wrap: wrap,
        saved: b.body || "",                    // what the store holds — the dirty baseline
        seeded: b.seeded_default || "",         // the operator-seeded backup — [Load defaults]
        mark: wrap.querySelector(".cpb-mark"),
      };
      // NOTE: `input`, not `change`, and it SAVES NOTHING — it only re-reads the dirty state.
      // The whole point of this card: an accidental edit must never reach the disk on its own.
      ta.addEventListener("input", function () { refreshRow(row); });
      wrap.querySelector(".cpb-clear").addEventListener("click", function () {
        ta.value = "";
        refreshRow(row);
        setStatus(row.status, CLEARED_MSG);
      });
      return box;
    }

    function renderPreset(p, reopen, keepDirty) {
      var wrap = document.createElement("div");
      wrap.className = "cpb-preset";
      wrap.setAttribute("data-preset", p.code);
      var bodyId = idPrefix + "-" + p.code;
      var boxes = p.boxes || [];
      var seeded = boxes.some(function (b) { return norm(b.seeded_default); });
      wrap.innerHTML =
        '<button type="button" class="cpb-preset-toggle" aria-expanded="false" aria-controls="' + esc(bodyId) + '">' +
          '<span class="cpb-caret" aria-hidden="true">▶</span>' +
          '<span class="cpb-preset-code">' + esc(p.code) + "</span>" +
          "<span>" + esc(p.label) + "</span>" +
          '<span class="cpb-preset-roles">' +
            boxes.map(function (b) { return esc(b.slot); }).join(" · ") +
          "</span>" +
          // WIRED comes from roles.WIRED_BOX_PRESETS via the API: a preset whose engine does not
          // read its boxes YET says so on its own row — the honest, self-updating version of the
          // page-wide "PLACEHOLDER: the engines do not read these boxes" note this replaces (which
          // stayed on both pages long after S1–S5 were wired, flatly contradicting the editor).
          (p.wired === false
            ? '<span class="cpb-unwired" title="this preset\'s engine does not read its boxes yet — ' +
              'edits here are saved, but reach no crew until its wiring card lands">not served yet</span>'
            : "") +
          '<span class="cpb-mark cpb-row-mark" hidden>● unsaved</span>' +
        "</button>" +
        '<div class="cpb-preset-body" id="' + esc(bodyId) + '">' +
          '<div class="cpb-boxes"></div>' +
          '<div class="cpb-actions">' +
            '<button type="button" class="cpb-save" disabled>Save prompts</button>' +
            '<button type="button" class="cpb-load-defaults"' + (seeded ? "" : " hidden") +
              ' title="fill these boxes from the operator-seeded backup ' +
              '(crew/prompt_boxes_defaults) — nothing is saved until you click Save prompts)">Load defaults</button>' +
            '<span class="cpb-status" role="status"></span>' +
          "</div>" +
        "</div>";

      var row = {
        code: p.code, wrap: wrap, boxes: [],
        saveBtn: wrap.querySelector(".cpb-save"),
        loadBtn: wrap.querySelector(".cpb-load-defaults"),
        status: wrap.querySelector(".cpb-status"),
        mark: wrap.querySelector(".cpb-row-mark"),
      };
      var boxHost = wrap.querySelector(".cpb-boxes");
      boxes.forEach(function (b) {
        var box = renderBox(row, b);
        row.boxes.push(box);
        boxHost.appendChild(box.wrap);
      });

      // A REFETCH must not eat an unsaved edit (re-opening a surface refetches — see crew.js /
      // settings.js). So the typed text survives the repaint, while `saved` still becomes the
      // body the server just told us is on disk: the box stays dirty against the CURRENT truth.
      var kept = keepDirty[p.code] || {};
      row.boxes.forEach(function (box) {
        if (Object.prototype.hasOwnProperty.call(kept, box.slot)) box.ta.value = kept[box.slot];
      });

      row.saveBtn.addEventListener("click", function () { save(row); });
      row.loadBtn.addEventListener("click", function () { loadDefaults(row); });

      var tog = wrap.querySelector(".cpb-preset-toggle");
      function setOpen(open) {
        wrap.classList.toggle("open", open);
        tog.setAttribute("aria-expanded", open ? "true" : "false");
      }
      row.setOpen = setOpen;   // scope sync (applyScope) opens/closes a row through this
      tog.addEventListener("click", function () {
        var open = !wrap.classList.contains("open");
        // A user/test clicking a NON-active preset row while Focused scope hides it must switch
        // scope to "all" first — otherwise the row stays hidden and its body never displays.
        if (scopeActive && p.code !== currentPreset) {
          scopeActive = false;
          applyScope();
        }
        setOpen(open);
        rememberPreset(p.code, open);
      });
      setOpen(!!reopen[p.code]);   // default COLLAPSED — only an explicit earlier open reopens it
      refreshRow(row);
      if (Object.keys(kept).length) setStatus(row.status, "Unsaved edits kept — click Save prompts to keep them");
      return row;
    }

    // The textareas the operator has edited but not saved, so a repaint can put them back.
    function dirtyValues() {
      var out = {};
      Object.keys(rows).forEach(function (code) {
        var row = rows[code];
        row.boxes.forEach(function (box) {
          if (!boxDirty(box)) return;
          (out[code] = out[code] || {})[box.slot] = box.ta.value;
        });
      });
      return out;
    }

    function renderPresets(list) {
      var reopen = openPresets();
      var keepDirty = dirtyValues();
      rows = {};
      host.innerHTML = "";
      if (!list.length) { host.innerHTML = '<div class="hint">no boxed presets</div>'; return; }
      list.forEach(function (p) {
        var row = renderPreset(p, reopen, keepDirty);
        rows[p.code] = row;
        host.appendChild(row.wrap);
      });
      applyScope();   // re-mark the active preset row + re-apply Focused/All visibility after a repaint
    }

    // cache:no-store on purpose: the OTHER surface may have edited a box since this page loaded,
    // and a cached box would show a body the store no longer holds.
    function fetchBoxes() {
      // `loaded` flips only after a SUCCESSFUL render: the hint that says a preset has no boxes
      // must not appear while the fetch is in flight (rows are empty then), nor after a failure.
      return fetch(API, { cache: "no-store" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (!d || !d.ok) throw new Error((d && d.error) || "load failed");
          maxChars = d.max_chars || maxChars;
          loaded = true;
          renderPresets(d.presets || []);
        })
        .catch(function (e) {
          loaded = false;   // a failed load must not latch: the next open retries
          rows = {};
          host.innerHTML = '<div class="cpb-status bad">Failed to load: ' + esc(e.message || e) + "</div>";
        });
    }

    // Scope switcher (Focused <active preset> vs All Presets) — the drawer header's two buttons.
    var sb = scopeButtons();
    if (sb.active) sb.active.addEventListener("click", function () { setScope(currentPreset, true); });
    if (sb.all) sb.all.addEventListener("click", function () { setScope(currentPreset, false); });

    return {
      load: function () { return loaded ? Promise.resolve() : fetchBoxes(); },   // lazy: once
      reload: fetchBoxes,                                                        // always refetch
      setScope: setScope,                                                        // Focused/All + active row
    };
  }

  window.CrewPromptBoxes = { mount: mount, api: API };
})();

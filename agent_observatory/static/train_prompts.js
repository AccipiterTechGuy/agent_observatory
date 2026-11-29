// TRAIN-MODULE: ✏ ROLE PROMPTS panel — the three editable ROLE-INSTRUCTION bodies the engine
// renders INSIDE each briefing (Coder/Auditor/Supervisor). Same store + same API as the
// Settings section (/api/train/prompts): one truth, no second copy. The panel is COLLAPSED by
// default (display:none ⇒ it costs the board zero space) and its open/closed state persists in
// localStorage. The engine-owned protocol block (join line, verdict commands, PASS|NEEDS_FIX|FAIL)
// is never part of these bodies — a bad edit can make an agent dumber, never the engine blind.
(function () {
  "use strict";
  var ROLES = ["co", "au", "su"];
  var LS_KEY = "train_prompts_open";
  var panel = document.getElementById("tc-prompts");
  var toggle = document.getElementById("tc-prompts-toggle");
  var saveBtn = document.getElementById("tc-prompts-save");
  var loadDefaultsBtn = document.getElementById("tc-prompts-load-defaults");
  var statusEl = document.getElementById("tc-prompts-status");
  if (!panel || !toggle) return;
  var defaults = {};
  var operatorDefaults = {};
  var loaded = false;

  function box(role) { return document.getElementById("tc-prompt-" + role); }
  function setStatus(text, bad) {
    if (!statusEl) return;
    statusEl.textContent = text || "";
    statusEl.className = "tc-prompts-status" + (bad ? " bad" : "");
  }
  function fill(d) {
    defaults = d.builtin_defaults || defaults;
    operatorDefaults = d.defaults || operatorDefaults;
    if (loadDefaultsBtn) {
      loadDefaultsBtn.hidden = !ROLES.some(function (role) { return (operatorDefaults[role] || "").trim(); });
    }
    ROLES.forEach(function (role) {
      var t = box(role);
      if (t && typeof d[role] === "string") t.value = d[role];
    });
  }
  // Lazy: the boxes only load the first time the panel is opened (a collapsed panel costs
  // the board nothing — no space, no request).
  function load() {
    if (loaded) return;
    loaded = true;
    fetch("/api/train/prompts", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d || !d.ok) throw new Error((d && d.error) || "load failed");
        fill(d);
      })
      .catch(function (e) { loaded = false; setStatus("Failed to load: " + (e.message || e), true); });
  }
  function save() {
    var body = {};
    ROLES.forEach(function (role) { var t = box(role); if (t) body[role] = t.value; });
    setStatus("Saving...");
    fetch("/api/train/prompts", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })
      .then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
      .then(function (res) {
        if (!res.r.ok || !res.d.ok) throw new Error(res.d.error || "save failed");
        fill(res.d);
        setStatus("Saved — the next departure uses this text");
      })
      .catch(function (e) { setStatus(e.message || "save failed", true); });
  }
  function setOpen(open) {
    panel.classList.toggle("open", open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) load();
  }

  var startOpen = false;
  try { startOpen = localStorage.getItem(LS_KEY) === "1"; } catch (_) {}
  setOpen(startOpen);   // default COLLAPSED — only an explicit earlier open reopens it

  toggle.addEventListener("click", function () {
    var open = !panel.classList.contains("open");
    setOpen(open);
    try { localStorage.setItem(LS_KEY, open ? "1" : "0"); } catch (_) {}
  });
  Array.prototype.forEach.call(panel.querySelectorAll(".tc-prompt-clear"), function (btn) {
    btn.addEventListener("click", function () {
      var role = btn.getAttribute("data-role");
      var t = box(role);
      if (!t) return;
      t.value = "";
      setStatus("Cleared — an empty box falls back to the built-in default; click Save prompts to keep it");
    });
  });
  if (saveBtn) saveBtn.addEventListener("click", save);
  if (loadDefaultsBtn) loadDefaultsBtn.addEventListener("click", function () {
    ROLES.forEach(function (role) {
      var t = box(role);
      if (t) t.value = operatorDefaults[role] || "";
    });
    setStatus("Loaded defaults — click Save prompts to keep it");
  });
})();

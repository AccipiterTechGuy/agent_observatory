/* obs_header.js — shared header behaviors for pages that DON'T load app.js.
 *
 * Ports the two self-contained header widgets from app.js so the
 * Terminal Page (/live_pty) gets the SAME upper bar as the main Live page:
 *   1. ⚙ Colors — per-state color theme panel (overrides saved in localStorage; the
 *      server writes nothing, so the read-only invariant is preserved).
 *   2. Restart UI — POST /api/ui/restart, then poll /api/health until the service is
 *      back and reload.
 *
 * Loaded ONLY on pages that lack app.js. The main Live page already wires these inside
 * app.js's startLive(), so it must NOT load this file (would be a harmless double-wire,
 * but we keep it single-source per page).
 */
(function () {
  "use strict";

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  // -------------------------------------------------------------- theme / colors
  const THEME_KEY = "obs.theme.v1";   // SAME key as app.js — overrides shared across pages
  const THEME_VARS = [
    { v: "--ask",    label: "Asking (needs you)" },
    { v: "--proc",   label: "Working" },
    { v: "--wait",   label: "Thinking" },
    { v: "--idle",   label: "Idle" },
    { v: "--accent", label: "Accent / selection" },
  ];
  const THEME_PRESETS = {
    "Default (navy asking)": {},
    "Royal asking":          { "--ask": "#3b6fff" },
    "Cyan asking":           { "--ask": "#22d3ee" },
    "Amber asking":          { "--ask": "#ffb454" },
    "Pink (original)":       { "--ask": "#ff79c6" },
  };

  function _readOverrides() {
    try { return JSON.parse(localStorage.getItem(THEME_KEY) || "{}") || {}; }
    catch (e) { return {}; }
  }
  function _writeOverrides(o) {
    try { localStorage.setItem(THEME_KEY, JSON.stringify(o)); } catch (e) {}
  }
  function applyStoredTheme() {
    const o = _readOverrides();
    THEME_VARS.forEach((t) => {
      if (o[t.v]) document.documentElement.style.setProperty(t.v, o[t.v]);
      else document.documentElement.style.removeProperty(t.v);   // fall back to CSS default
    });
  }
  function _curColor(varName) {
    const o = _readOverrides();
    if (o[varName]) return o[varName];
    const c = getComputedStyle(document.documentElement).getPropertyValue(varName).trim();
    return /^#[0-9a-fA-F]{6}$/.test(c) ? c : "#888888";
  }
  // Shared theme API consumed by the Settings page picker (static/settings.js builds the inline
  // editor + live preview from this). applyStoredTheme() already ran on load above, so saved
  // colors are applied on every page that loads this script.
  window.ObsTheme = {
    VARS: THEME_VARS, PRESETS: THEME_PRESETS,
    read: _readOverrides, write: _writeOverrides, apply: applyStoredTheme, cur: _curColor,
  };

  function wireSettings() {
    const btn = document.querySelector(".settings-toggle");
    const panel = document.getElementById("settings-panel");
    if (!btn || !panel || panel.dataset.wired) return;
    panel.dataset.wired = "1";

    function rebuildInputs() {
      panel.querySelectorAll("input[type=color]").forEach((inp) => {
        inp.value = _curColor(inp.dataset.var);
      });
    }

    const pres = el("div", "set-presets");
    pres.appendChild(el("div", "set-h", "Preset styles"));
    Object.keys(THEME_PRESETS).forEach((name) => {
      const b = el("button", "set-preset", name);
      b.addEventListener("click", () => {
        _writeOverrides(Object.assign({}, THEME_PRESETS[name]));
        applyStoredTheme(); rebuildInputs();
      });
      pres.appendChild(b);
    });
    panel.appendChild(pres);

    const rows = el("div", "set-rows");
    rows.appendChild(el("div", "set-h", "Custom colors"));
    THEME_VARS.forEach((t) => {
      const row = el("label", "set-row");
      row.appendChild(el("span", "set-label", t.label));
      const inp = document.createElement("input");
      inp.type = "color"; inp.dataset.var = t.v; inp.value = _curColor(t.v);
      inp.addEventListener("input", () => {
        const o = _readOverrides(); o[t.v] = inp.value; _writeOverrides(o);
        document.documentElement.style.setProperty(t.v, inp.value);
      });
      row.appendChild(inp);
      rows.appendChild(row);
    });
    panel.appendChild(rows);

    const reset = el("button", "set-reset", "Reset to defaults");
    reset.addEventListener("click", () => { _writeOverrides({}); applyStoredTheme(); rebuildInputs(); });
    panel.appendChild(reset);

    btn.addEventListener("click", (e) => { e.stopPropagation(); panel.hidden = !panel.hidden; });
    document.addEventListener("click", (e) => {
      if (!panel.hidden && !panel.contains(e.target) && e.target !== btn) panel.hidden = true;
    });
  }

  // -------------------------------------------------------------- Restart UI
  function wireRestartButtons() {
    Array.prototype.forEach.call(document.querySelectorAll(".btn.restart-ui"), function (b) {
      if (b.dataset.restartWired === "1") return;
      b.dataset.restartWired = "1";
      const original = b.textContent || "Restart UI";
      function restore(label) {
        b.textContent = label || original;
        b.disabled = false;
      }
      function pollUntilBack(deadline) {
        if (Date.now() > deadline) { restore("Restart timed out"); setTimeout(() => restore(), 2500); return; }
        fetch("/api/health?restart_probe=" + Date.now(), { cache: "no-store" })
          .then((r) => {
            if (!r.ok) throw new Error("not ready");
            location.reload();
          })
          .catch(() => setTimeout(() => pollUntilBack(deadline), 700));
      }
      b.addEventListener("click", async function () {
        if (!window.confirm("Restart the observatory UI at " + window.location.host + "?")) return;
        b.disabled = true;
        b.textContent = "Restarting...";
        try {
          const r = await fetch("/api/ui/restart", { method: "POST", cache: "no-store" });
          const d = await r.json().catch(function () { return {}; });
          if (!r.ok || !d.ok) throw new Error(d.error || "restart failed");
          setTimeout(() => pollUntilBack(Date.now() + 15000), 1500);
        } catch (e) {
          restore("Restart failed");
          setTimeout(() => restore(), 2500);
        }
      });
    });
  }

  // Scripts are loaded at end of <body>, so the header DOM is already parsed.
  applyStoredTheme();
  wireSettings();
  wireRestartButtons();
})();

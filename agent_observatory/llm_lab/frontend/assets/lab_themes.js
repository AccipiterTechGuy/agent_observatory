"use strict";
/*
+==============================================================================+
|               LLM LAB V2 — 4-THEME CHAT COLOR CONTROLLER MODULE              |
|                              js/lab_themes.js                                |
+==============================================================================+
|  Target Production Path: llm_lab/frontend/assets/lab_themes.js               |
|                                                                              |
|  Controls the 4 swappable User + Local LLM writing color themes:                |
|    1. "cyber-cyan"     — Soft blue-grey user text & warm grey LLM text      |
|    2. "emerald-amber"  — Warm grey user text & sage-grey LLM text  |
|    3. "violet-rose"    — Rose-grey user text & lavender-grey LLM text|
+==============================================================================+
*/

(function initLabThemes() {
  const STORAGE_KEY = "lab_chat_theme";
  const VALID_THEMES = ["cyber-cyan", "emerald-amber", "violet-rose", "neutral"];
  const HASH_MAP = {
    "#theme-1": "cyber-cyan",
    "#theme-cyan": "cyber-cyan",
    "#theme-2": "emerald-amber",
    "#theme-emerald": "emerald-amber",
    "#theme-3": "violet-rose",
    "#theme-violet": "violet-rose",
    "#theme-4": "neutral",
    "#theme-neutral": "neutral"
  };

  function setChatTheme(themeId, persist = true) {
    const chosen = VALID_THEMES.includes(themeId) ? themeId : "cyber-cyan";
    document.body.setAttribute("data-chat-theme", chosen);
    if (persist) {
      try { localStorage.setItem(STORAGE_KEY, chosen); } catch (_) {}
    }
    document.querySelectorAll(".theme-btn[data-theme]").forEach((btn) => {
      const active = btn.getAttribute("data-theme") === chosen;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
  }

  function resolveInitialTheme() {
    const hashTheme = HASH_MAP[window.location.hash];
    if (hashTheme) return hashTheme;
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved && VALID_THEMES.includes(saved)) return saved;
    } catch (_) {}
    return "cyber-cyan";
  }

  function bindThemeButtons() {
    document.querySelectorAll(".theme-btn[data-theme]").forEach((btn) => {
      btn.addEventListener("click", () => {
        setChatTheme(btn.getAttribute("data-theme"), true);
      });
    });
    const initial = resolveInitialTheme();
    setChatTheme(initial, !HASH_MAP[window.location.hash]);
  }

  window.LabThemes = { setChatTheme, VALID_THEMES };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindThemeButtons);
  } else {
    bindThemeButtons();
  }
})();

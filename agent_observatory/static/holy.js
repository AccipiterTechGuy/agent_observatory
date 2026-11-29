/* Holy Center — the local baker persona editor on the HologramChat page (/talk).
 *
 * The local-LLM head's "lab" backend answers through /api/holy/chat with the idea-baker
 * persona; this file wires its ONE surviving editor: the editable system prompt. It moved
 * from the retired browser HologramChat to the desktop activation page (talk_station.html)
 * on 2026-10-30 — the conversation itself belongs to the desktop app. (BAKER→TRAIN M3
 * already removed the cooked-plans list and stamp bread; nothing here lists or launches.)
 *
 * Active edits go through /api/holy/system-prompt -> holy_api -> persona.py; the
 * tracked default stays immutable. PUT /default immediately restores that baseline.
 */
(function () {
  "use strict";

  var section = document.getElementById("holy-center");
  if (!section) return;   // a page without the persona panel

  // ---- elements ----
  var spText = document.getElementById("holy-sp-text");
  var spSave = document.getElementById("holy-sp-save");
  var spDefault = document.getElementById("holy-sp-default");
  var spStatus = document.getElementById("holy-sp-status");
  var spDetails = document.getElementById("holy-sysprompt");

  var personaLoaded = false;

  // ---- editable system prompt (persona) ----
  function setSpStatus(msg, kind) {
    if (!spStatus) return;
    spStatus.textContent = msg || "";
    spStatus.classList.remove("ok", "bad");
    if (kind) spStatus.classList.add(kind);
  }
  function loadPersona() {
    return fetch("/api/holy/system-prompt", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.ok) { if (spText) spText.value = d.text || ""; personaLoaded = true; setSpStatus("loaded", "ok"); }
        else setSpStatus((d && d.error) || "load failed", "bad");
      }).catch(function () { setSpStatus("load failed", "bad"); });
  }
  function loadDefaultPersona() {
    if (spDefault) spDefault.disabled = true;
    setSpStatus("restoring default…");
    return fetch("/api/holy/system-prompt/default", { method: "PUT" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.ok) {
          if (spText) spText.value = d.text || "";
          setSpStatus("default restored — applies next session", "ok");
        } else setSpStatus((d && d.error) || "default restore failed", "bad");
      }).catch(function () { setSpStatus("default restore failed", "bad"); })
      .finally(function () { if (spDefault) spDefault.disabled = false; });
  }
  if (spSave) spSave.addEventListener("click", function () {
    if (!spText) return;
    spSave.disabled = true; setSpStatus("saving…");
    fetch("/api/holy/system-prompt", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: spText.value })
    }).then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.ok) { if (spText) spText.value = d.text || spText.value; setSpStatus("changes saved — applies next session", "ok"); }
        else setSpStatus((d && d.error) || "save failed", "bad");
      }).catch(function () { setSpStatus("save failed", "bad"); })
      .finally(function () { spSave.disabled = false; });
  });
  if (spDefault) spDefault.addEventListener("click", function () { loadDefaultPersona(); });
  // lazy-load the persona the first time the panel is expanded (keeps first paint cheap)
  if (spDetails) spDetails.addEventListener("toggle", function () {
    if (spDetails.open && !personaLoaded) loadPersona();
  });
})();

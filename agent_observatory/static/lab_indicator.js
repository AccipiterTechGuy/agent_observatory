/* lab_indicator.js — shared by the Live (/) and Terminal (/live_pty) pages.
 *
 * (1) Header indicator: shows whether the LLM Lab has a model loaded in VRAM, by
 *     polling the CHEAP /api/lab/ping (lab_state only — no nvidia-smi). A coloured dot
 *     + the loaded model name; amber while the server is starting; grey when idle.
 * (2) "+ Local LLM" spawn button(s) (class .spawn-local): enabled ONLY when a model is
 *     ready, and POST /api/local_agent/lab to spawn a wavefront soldier bound to that
 *     loaded model (the server resolves the model + injects env; the pane is labelled by
 *     the model name).
 *
 * Plain DOM, no build step. Fails silently if the lab/endpoint is unavailable. */
(function () {
  "use strict";

  // ``delay`` is ms or a function returning ms; ``immediate`` runs the first call now (instead of
  // a bare call followed by the timer, which could overlap them). stop() ends the chain (an
  // in-flight call still finishes, and nothing is scheduled after it).
  function awaitedEvery(fn, delay, immediate) {
    var handle = null, stopped = false;
    function next() { return typeof delay === "function" ? delay() : delay; }
    function tick() {
      handle = null;
      if (stopped) return;
      var done = function () { if (!stopped) handle = setTimeout(tick, next()); };
      var p;
      try { p = fn(); } catch (e) { p = null; }
      Promise.resolve(p).then(done, done);
    }
    if (immediate) tick(); else handle = setTimeout(tick, next());
    return { stop: function () { stopped = true; if (handle) clearTimeout(handle); handle = null; } };
  }
  var POLL_MS = 4000;
  var labReady = false;
  var lastModel = null;

  function pill() { return document.getElementById("lab-indicator"); }
  function localButtons() { return document.querySelectorAll(".spawn-local"); }

  function render(state) {
    labReady = !!state.ready;
    lastModel = state.model || null;
    var el = pill();
    if (el) {
      var lbl = el.querySelector(".lab-label");
      el.classList.remove("ready", "loading", "idle");
      if (state.ready) {
        el.classList.add("ready");
        if (lbl) lbl.textContent = state.model || "model";
        el.title = "LLM Lab: " + (state.model || "model") + " loaded in VRAM";
      } else if (state.running) {
        el.classList.add("loading");
        if (lbl) lbl.textContent = "loading…";
        el.title = "LLM Lab: server starting…";
      } else {
        el.classList.add("idle");
        if (lbl) lbl.textContent = "Lab idle";
        el.title = "LLM Lab: no model loaded — open the LAB page to start one";
      }
      el.style.display = "";
    }
    localButtons().forEach(function (b) {
      b.disabled = !labReady;
      b.title = labReady
        ? "spawn a wavefront soldier on the local model (" + (lastModel || "") + ")"
        : "start a model on the LAB page first";
    });
  }

  async function poll() {
    try {
      var r = await fetch("/api/lab/ping", { cache: "no-store" });
      if (!r.ok) throw new Error("ping " + r.status);
      render(await r.json());
    } catch (e) {
      render({ running: false, ready: false, model: null });
    }
  }

  var spawning = false;
  async function spawnLocal(btn) {
    if (spawning || !labReady) return;
    spawning = true;
    var prev = btn.textContent;
    btn.disabled = true;
    btn.textContent = "spawning…";
    try {
      var r = await fetch("/api/local_agent/lab", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: "{}",
      });
      var j = await r.json();
      if (!j.ok) alert("local-LLM spawn failed: " + (j.error || r.status));
      // success: the page's own terminal poll (2.5s/3s) picks up the new pane.
    } catch (e) {
      alert("local-LLM spawn failed: " + e);
    } finally {
      spawning = false;
      btn.textContent = prev;
      btn.disabled = !labReady;
    }
  }

  function wire() {
    localButtons().forEach(function (b) {
      if (b.dataset.localWired) return;     // idempotent (init may run twice)
      b.dataset.localWired = "1";
      // Mouse-only, matching the spawn-button convention (Enter/Space go to a terminal).
      b.addEventListener("click", function (ev) {
        if (ev.detail === 0) return;
        b.blur();
        spawnLocal(b);
      });
      b.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") ev.preventDefault();
      });
    });
  }

  function init() { wire(); awaitedEvery(poll, POLL_MS, true); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();

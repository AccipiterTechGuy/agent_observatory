// TRAIN-MODULE: AUTO-FEED arming switch (topbar) — observed 2026-07-06: the switch lives ON the
// train page; rails + ON = cards depart automatically (that's the design). Confirm-guarded
// when arming with sealed cards already on the rails (the arming philosophy).
(function () {
  var btn = document.getElementById("tc-feedswitch");
  var stateB = document.getElementById("tc-feedswitch-state");
  var pillTxt = document.getElementById("train-state-txt");
  var stopBtn = document.getElementById("tc-stop");     // ⏹ STOP (T4-STOP)
  var engineLight = document.getElementById("tc-engine-light");  // 🟢 engine-running light
  var liveCountEl = document.getElementById("tc-live-count");     // "N live" badge
  var liveCountTxt = document.getElementById("tc-live-count-txt");
  if (!btn) return;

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
  // TRAIN-MODULE: live-crew count badge (crew GHOST-RECONCILE nro 2b) — piggybacks on THIS
  // poll cycle (no new timer, so no new idle-CPU cost — the whole point of the last card) and
  // is skipped while the tab is hidden, same spirit as the adaptive poll cadence app.js/
  // pty_grid.js added for the terminal polls.
  function pollLiveCount() {
    if (!liveCountEl || document.hidden) return;
    return fetch("/api/crew/live_count", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        var n = (d && typeof d.live === "number") ? d.live : null;
        if (n === null) {
          liveCountEl.setAttribute("data-live", "unknown");
          if (liveCountTxt) liveCountTxt.textContent = "— live";
          liveCountEl.title = "live crews (count unavailable)";
        } else {
          liveCountEl.setAttribute("data-live", n === 0 ? "0" : "n");
          if (liveCountTxt) liveCountTxt.textContent = n + " live";
          var ids = (d && d.ids) || [];
          liveCountEl.title = ids.length ? "live crews: " + ids.join(", ") : "live crews";
        }
      })
      .catch(function () {
        liveCountEl.setAttribute("data-live", "unknown");
        if (liveCountTxt) liveCountTxt.textContent = "— live";
        liveCountEl.title = "live crews (count unavailable)";
      });
  }
  var cur = false;
  var activeCard = null;   // slug of the in_progress card, or null when idle
  var running = [];        // 🛤 every in_progress card — one per lane with lanes on
  var stopLbl = stopBtn && stopBtn.querySelector(".tc-stop-lbl");
  function paint(on, active) {
    cur = !!on;
    activeCard = active || null;
    btn.setAttribute("data-state", cur ? "on" : "off");
    if (stateB) stateB.textContent = cur ? "ON" : "OFF";
    if (pillTxt) {
      if (running.length > 1) pillTxt.textContent = "running: " + running.length + " trains";
      else if (activeCard) pillTxt.textContent = "departing: " + activeCard;
      else if (!cur) pillTxt.textContent = "manual · flip AUTO-FEED to arm";
      else pillTxt.textContent = "AUTO-FEED armed · watching the rails";
    }
    // ⏹ STOP + 🟢 light track the LIVE run, independent of the AUTO-FEED toggle (a manual
    // `--live` departure is just as live). Button visible/enabled only while a run is active.
    // 🛤 It stops EVERY lane's train; with more than one running it says so (STOP ALL (N)) —
    // one train alone is stopped from its card's ⓘ (⏹ Stop this train).
    if (engineLight) engineLight.setAttribute("data-live", activeCard ? "1" : "0");
    if (stopBtn) {
      stopBtn.hidden = !activeCard;
      stopBtn.disabled = !activeCard;
      if (stopLbl) stopLbl.textContent = running.length > 1 ? "STOP ALL (" + running.length + ")" : "STOP";
      stopBtn.title = running.length > 1
        ? "STOP ALL " + running.length + " running trains (every lane). To stop one train, use ⏹ Stop this train in its card's ⓘ."
        : "STOP the active run: the engine halts, the agents are told to stop, and the card becomes movable";
    }
  }
  function poll() {
    var settings = fetch("/api/train/settings", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (s) {
        // Cache for the landing-hold strip: it renders in a different closure and needs
        // the autoclose delay to show WHEN a hold clears (local time), without a second poll.
        window.__trainAutocloseOn = !!s.autoclose_panes;
        window.__trainAutofeedOn = !!s.autofeed;          // the card drawer's "why it hasn't left"
        window.__trainAutocloseMin = (typeof s.autoclose_delay_minutes === "number")
          ? s.autoclose_delay_minutes : null;
        var requestedAt = performance.now();   // same clock as the board's fence; the board drops an answer older than its last write
        return fetch("/api/train/state", { cache: "no-store" })
          .then(function (r) { return r.json(); })
          .then(function (st) {
            var active = null, rails = 0;
            running = [];
            (st.cards || []).forEach(function (c) {
              if (c.status === "in_progress") { active = c.slug; running.push(c); }
              if (c.status === "on_rails") rails++;
            });
            btn._rails = rails;
            paint(!!s.autofeed, active);
            // 🔄 the board re-draws from this same answer when the engine moved something
            var ev = new CustomEvent("train:state", { detail: st });
            ev.requestedAt = requestedAt;
            window.dispatchEvent(ev);
          });
      })
      .catch(function () {});
    return Promise.all([settings, pollLiveCount()]);   // the awaited poll timer waits for both
  }
  btn.addEventListener("click", function () {
    var next = !cur;
    if (next) {
      var n = btn._rails || 0;
      var msg = n
        ? n + " sealed card(s) are on the rails and will start departing one by one. Arm the AUTO-FEED?"
        : "Arm the AUTO-FEED? Cards you place on the rails will depart automatically.";
      if (!window.confirm(msg)) return;
    }
    fetch("/api/train/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ autofeed: next }),
    })
      .then(function (r) { return r.json(); })
      .then(function (d) { if (d && d.ok) paint(!!d.autofeed, activeCard); poll(); })
      .catch(function () {});
  });
  // ⏹ STOP — confirm-guarded halt of the active run (T4-STOP). Halts the engine, ESC + tells
  // the panes to stop, and moves the card to ⛔ BLOCKED (movable) so the human can pull it back.
  if (stopBtn) {
    stopBtn.addEventListener("click", function () {
      if (stopBtn.disabled) return;
      var msg = running.length > 1
        ? "Stop ALL " + running.length + " running trains (lanes "
          + running.map(function (c) { return c.lane || 1; }).sort().join(", ") + ")? Every lane halts: "
          + "the agents are told to stop, the cards go ⛔ Blocked (movable), and AUTO-FEED is disarmed "
          + "(no card departs until you re-arm it). To stop just one train, use ⏹ Stop this train in its card's ⓘ."
        : "Stop the train? The engine halts, the agents are told to stop, the card becomes movable, and AUTO-FEED is disarmed (no card departs until you re-arm it).";
      if (!window.confirm(msg)) return;
      stopBtn.disabled = true;
      // Say what the stop did — a silent click on a run with no live engine read as "nothing
      // happened" (2026-10-02). The board re-draws from the poll's "train:state".
      var say = function (m) { if (window.trainToast) window.trainToast(m, 8000); };
      fetch("/api/train/stop", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" })
        .then(function (r) { return r.json(); })
        .then(function (d) { say(d && d.ok ? "⏹ " + (d.note || "stopped") : "Stop failed: " + ((d && d.error) || "?")); poll(); })
        .catch(function (e) { say("Stop failed: " + e.message); poll(); });
    });
  }
  // ⟳ Restart obs — UNSTICK then restart. Its own control (not the shared .restart-ui), because
  // the board can freeze on a run whose DRIVER DIED mid-flight (2026-07-21): a plain restart alone
  // does not clear that. Step 1 POSTs /api/train/unstick (clear a stale departure lock + orphan any
  // run no live driver still holds — a running crew is never touched); step 2 restarts obs and
  // reloads once /api/health answers, exactly like the shared restart control.
  var restartBtn = document.getElementById("tc-restart-btn");
  if (restartBtn) {
    restartBtn.addEventListener("click", function () {
      if (restartBtn.disabled) return;
      if (!window.confirm("Free the board and restart the observatory?\n\nClears a stale departure lock and orphans any run whose driver died mid-flight, then restarts obs. A genuinely-running crew is never touched.")) return;
      var original = restartBtn.textContent;
      restartBtn.disabled = true;
      restartBtn.textContent = "Freeing…";
      function restore(label) { restartBtn.textContent = label || original; restartBtn.disabled = false; }
      function pollBack(deadline) {
        if (Date.now() > deadline) { restore("Restart timed out"); setTimeout(function () { restore(); }, 2500); return; }
        fetch("/api/health?restart_probe=" + Date.now(), { cache: "no-store" })
          .then(function (r) { if (!r.ok) throw new Error("not ready"); location.reload(); })
          .catch(function () { setTimeout(function () { pollBack(deadline); }, 700); });
      }
      fetch("/api/train/unstick", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" })
        .then(function (r) { return r.json().catch(function () { return {}; }); })
        .then(function () {
          restartBtn.textContent = "Restarting…";
          return fetch("/api/ui/restart", { method: "POST", cache: "no-store" });
        })
        .then(function (r) { return r.json().catch(function () { return {}; }); })
        .then(function (d) {
          if (!d || !d.ok) throw new Error((d && d.error) || "restart failed");
          setTimeout(function () { pollBack(Date.now() + 15000); }, 1500);
        })
        .catch(function () { restore("Restart failed"); setTimeout(function () { restore(); }, 2500); });
    });
  }
  // Returning to the tab is the moment the badge's own hidden-tab pause (pollLiveCount) makes it
  // go stale — refresh it immediately instead of waiting out the rest of the 8s cycle.
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) pollLiveCount();
  });
  awaitedEvery(poll, 8000, true);
})();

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

  function el(id) { return document.getElementById(id); }
  var loopEngine = {};   // last-loaded loop_engine block (carries revision + enrolled/excluded to preserve)
  var hcFloor = false;   // HOLY_CENTER_ARM_LAUNCH=0 forces Crew sending off (emergency floor)
  var wfDefaultWorkspace = "~/agent_observatory_v1/sandbox";  // shown as the workspace placeholder
  var paneGridTileCount = 0;
  var paneGridSaveTimer = null;

  // Holy Center — Local LLM (row 16): the two lane pills MIRROR their checkbox live. The
  // Crew-sending pill also reflects the emergency env floor (forced OFF even when ticked).
  function updateHcState() {
    var p = el("hc-planning"), pr = el("hc-planning-readout");
    if (pr) {
      var on = !!(p && p.checked);
      pr.textContent = on ? "on" : "off";
      pr.classList.toggle("on", on);
      pr.classList.toggle("warn", !on);
    }
    var s = el("hc-sending"), sr = el("hc-sending-readout");
    if (sr) {
      var son = !!(s && s.checked) && !hcFloor;
      sr.textContent = hcFloor ? "off · floor" : (s && s.checked ? "on" : "off");
      sr.classList.toggle("on", son);
      sr.classList.toggle("warn", !son);
    }
    var fn = el("hc-floor-note"); if (fn) fn.hidden = !hcFloor;
  }

  // AUTO-SAVE the two Holy Center lanes the instant a switch changes (no Save button, no
  // restart — the server reads them at call time). The store preserves every other key.
  async function saveHolyCenter() {
    var p = el("hc-planning"), s = el("hc-sending");
    if (!p || !s) return;
    setStatus("Saving...");
    try {
      var rr = await fetch("/api/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ holy_center: { planning_enabled: p.checked, crew_sending_enabled: s.checked } }),
      });
      var dd = await rr.json().catch(function () { return {}; });
      if (!rr.ok || !dd.ok) throw new Error(dd.error || "save failed");
      hcFloor = !!(dd.holy_center && dd.holy_center.env_floor);
      updateHcState();
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  function loadStationStatus() {
    var box = el("holo-station-status");
    if (!box) return;
    function chip(id, kind, text) {
      var c = el(id);
      if (!c) return;
      c.className = "holo-chip " + kind;
      c.textContent = text;
    }
    fetch("/api/head_station/status", { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (d) {
      var c = d.config || {}, h = d.url_handler || {}, p = d.presentation || {}, L = [];
      chip("holo-chip-installed", d.installed ? "ok" : "bad", d.installed ? "Installed" : "Not installed");
      chip("holo-chip-handler", h.registered ? "ok" : "bad",
           h.registered ? "Link handler registered" : "Link handler missing");
      chip("holo-chip-running", d.running ? "ok" : "warn", d.running
        ? "Running · " + (p.mode === "station" ? "Station" : "heads") + " mode" : "Not running");
      if (!d.installed || !h.registered) L.push("Setup needed: run " + (d.install_command || "agent_observatory/bin/heads install") + " once, or press Set up on the HologramChat page.");
      if (d.running && !d.runs_this_checkout) L.push("The running heads are not this checkout's code — Restart heads on the HologramChat page (or " + (d.restart_command || "bin/heads restart") + ").");
      L.push("Start at login: " + (d.autostart_on ? "on" : "off") + " (opt-in, inside the Station)");
      if (c.exists) {
        L.push("Microphone: " + (c.input_device ? (c.input_label || c.input_device) : "Automatic — plugged-in mic, else Bluetooth headset mic, else virtual") +
               (c.allow_test_input ? " · test input allowed" : ""));
        L.push("Shortcuts: push-to-talk " + (c.hotkey_ptt || "—") + " · channel " + (c.hotkey_channel || "—"));
      }
      if ((d.runtime_modules_missing || []).length) {
        L.push("Stale install: missing " + d.runtime_modules_missing.join(", ") + " — re-run the installer");
      }
      box.textContent = L.join("\n");
    }).catch(function (e) { box.textContent = "desktop status unavailable: " + (e && e.message ? e.message : e); });
  }

  // Suite services: "Start voice with the suite" (operator_settings suite.start_voice, default ON).
  // AUTO-SAVES on change; suitectl reads it at the next start / observatory restart.
  function paintStartVoice(on) {
    var cb = el("suite-start-voice"), rd = el("suite-start-voice-readout");
    if (cb) cb.checked = on;
    if (rd) { rd.textContent = on ? "on" : "off"; rd.classList.toggle("on", on); rd.classList.toggle("warn", !on); }
  }
  async function saveStartVoice() {
    var cb = el("suite-start-voice");
    if (!cb) return;
    var want = !!cb.checked;
    setStatus("Saving...");
    try {
      var rr = await fetch("/api/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ suite: { start_voice: want } }),
      });
      var dd = await rr.json().catch(function () { return {}; });
      if (!rr.ok || !dd.ok) throw new Error(dd.error || "save failed");
      paintStartVoice(((((dd || {}).settings) || {}).suite || {}).start_voice !== false);
      setStatus("Saved");
    } catch (e) {
      paintStartVoice(!want);                 // the save failed: show what is really stored
      setStatus(e.message || "save failed", true);
    }
  }

  // Chat history — Conversation transcript source: a two-position segmented control
  // (screen | provider). AUTO-SAVES on click; applies to panes spawned AFTER the change.
  function setChatSource(v) {
    var group = el("ch-source");
    if (group) {
      var segs = group.querySelectorAll(".seg");
      for (var i = 0; i < segs.length; i++) segs[i].classList.toggle("on", segs[i].dataset.src === v);
    }
    var read = el("ch-source-readout");
    if (read) {
      read.textContent = v;
      read.classList.toggle("on", v === "provider");
    }
  }

  async function saveChatSource(v) {
    setStatus("Saving...");
    try {
      var rr = await fetch("/api/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chat_history: { transcript_source: v } }),
      });
      var dd = await rr.json().catch(function () { return {}; });
      if (!rr.ok || !dd.ok) throw new Error(dd.error || "save failed");
      var saved = (((dd && dd.settings) || {}).chat_history) || {};
      setChatSource(saved.transcript_source === "provider" ? "provider" : "screen");
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  // Terminal-grid buffer estimate from the measured xterm model. Decimal MB is intentional.
  function paneGridCostMb(tileCount, scrollback) {
    return Number(tileCount || 0) * (Number(scrollback || 0) + 300) * 300 * 12 / 1000000;
  }
  window.PaneGridCostMb = paneGridCostMb;   // tiny pure seam for the arithmetic regression test

  function paneGridValues() {
    return {
      max_live: Number(el("pg-max-live").value),
      scrollback: Number(el("pg-scrollback").value),
      detached_render: el("pg-detached-render").value,
      attach_margin_px: Number(el("pg-attach-margin").value),
      repaint_ms: Number(el("pg-repaint-ms").value),
    };
  }

  function updatePaneGridReadouts() {
    if (!el("pg-max-live")) return;
    var pg = paneGridValues();
    el("pg-max-live-readout").textContent = pg.max_live + " attached";
    el("pg-scrollback-readout").textContent = pg.scrollback.toLocaleString() + " rows";
    el("pg-detached-readout").textContent = pg.detached_render;
    el("pg-attach-margin-readout").textContent = pg.attach_margin_px + " px";
    el("pg-repaint-readout").textContent = pg.repaint_ms + " ms";
    var mb = paneGridCostMb(paneGridTileCount, pg.scrollback);
    el("pg-cost-readout").textContent = "Estimated xterm buffers: " + paneGridTileCount +
      " tile" + (paneGridTileCount === 1 ? "" : "s") + " × " +
      (pg.scrollback + 300).toLocaleString() + " rows × 300 cols × 12 bytes = " +
      mb.toFixed(2) + " MB";
  }

  function paintPaneGrid(pg) {
    pg = pg || {};
    if (!el("pg-max-live")) return;
    el("pg-max-live").value = Number(pg.max_live || 6);
    el("pg-scrollback").value = Number(pg.scrollback || 3000);
    el("pg-detached-render").value = pg.detached_render === "blank" ? "blank" : "snapshot";
    el("pg-attach-margin").value = Number(pg.attach_margin_px == null ? 200 : pg.attach_margin_px);
    el("pg-repaint-ms").value = Number(pg.repaint_ms || 500);
    updatePaneGridReadouts();
  }

  async function savePaneGrid() {
    paneGridSaveTimer = null;
    if (!el("pg-max-live")) return;
    setStatus("Saving...");
    try {
      var rr = await fetch("/api/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pane_grid: paneGridValues() }),
      });
      var dd = await rr.json().catch(function () { return {}; });
      if (!rr.ok || !dd.ok) throw new Error(dd.error || "save failed");
      paintPaneGrid((((dd || {}).settings || {}).pane_grid) || {});
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  function schedulePaneGridSave() {
    updatePaneGridReadouts();
    if (paneGridSaveTimer) clearTimeout(paneGridSaveTimer);
    paneGridSaveTimer = setTimeout(savePaneGrid, 300);
  }

  function refreshPaneGridTileCount() {
    fetch("/api/terminals", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) {
        paneGridTileCount = Array.isArray(d.terminals) ? d.terminals.length : 0;
        updatePaneGridReadouts();
      }).catch(function () { /* the settings remain editable while ptyd is unavailable */ });
  }

  // The "on/off" pill MIRRORS the checkbox live (so it never contradicts a tick), not the saved state.
  function updateLeState() {
    var leEn = el("le-enabled"), leRead = el("le-enabled-readout");
    if (leRead) {
      var on = !!(leEn && leEn.checked);
      leRead.textContent = on ? "on" : "off";
      leRead.classList.toggle("on", on);
    }
    var leDry = el("le-dry"), dRead = el("le-dry-readout");
    if (dRead) {
      var dry = !!(leDry && leDry.checked);
      dRead.textContent = dry ? "observe" : "ARMED";
      dRead.classList.toggle("on", dry);     // green when safe (observe)
      dRead.classList.toggle("warn", !dry);  // red when armed (real sends)
    }
  }

  // ---- Loop Engine DETECTION RULES editor ---------------------------------------------------
  // Renders the DEFINED rules straight from the three rule files (which stay the source of truth)
  // and posts single, validated edits back. Every accepted edit bumps the rules revision and the
  // running supervisor reloads on its next tick — no observatory restart.

  function ruleActionLabel(r) {
    var bits = [r.action];
    if (r.retry_schedule && r.retry_schedule.length) bits.push(r.retry_schedule.join(" → "));
    if (r.safety_buffer_minutes) bits.push("+" + r.safety_buffer_minutes + "m buffer");
    return bits.join(" · ");
  }

  async function postRuleEdit(payload) {
    var rr = await fetch("/api/loop_engine/rules", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    var dd = await rr.json().catch(function () { return {}; });
    if (!rr.ok || !dd.ok) throw new Error(dd.error || "rule edit failed");
    return dd;
  }

  // One handler for every button in the rules pane (delegated, so re-rendering never orphans it).
  async function onRuleAction(ev) {
    var btn = ev.target.closest("[data-le-op]");
    if (!btn) return;
    var op = btn.getAttribute("data-le-op");
    var bucket = btn.getAttribute("data-bucket");
    var rule = btn.getAttribute("data-rule");
    var index = Number(btn.getAttribute("data-index") || 0);
    var payload = { op: op, bucket: bucket, rule: rule, index: index };
    try {
      if (op === "set_enabled") {
        payload.enabled = btn.getAttribute("data-enabled") === "1";
      } else if (op === "remove_pattern") {
        if (!window.confirm("Remove this pattern from " + rule + "?")) return;
      } else if (op === "add_pattern" || op === "edit_pattern") {
        var current = op === "edit_pattern" ? (btn.getAttribute("data-pattern") || "") : "";
        var next = window.prompt(
          op === "add_pattern"
            ? "New pattern for " + rule + " (structure, not a bare token):"
            : "Edit pattern " + (index + 1) + " of " + rule + ":", current);
        if (next === null) return;
        payload.pattern = next;
      }
      setStatus("Saving rule...");
      await postRuleEdit(payload);
      await loadRules();
      setStatus("Rule saved — live on the engine's next tick");
    } catch (e) {
      setStatus(e.message || "rule edit failed", true);
    }
  }

  // Every field below is read from the rule files (and every one is editable through the API), so
  // each is escaped for the text or quoted attribute it lands in (security audit 2026-11-14,
  // item 3); the delegated handler reads data-bucket / data-rule / data-pattern back verbatim.
  function renderRules(data) {
    var host = el("le-rules");
    if (!host) return;
    host.setAttribute("data-revision", String(data.revision || 0));
    var html = ['<p class="hint">' + escHtml(data.total || 0) + " rules defined · revision "
                + escHtml(data.revision || 0) + "</p>"];
    (data.buckets || []).forEach(function (b) {
      var bucket = escHtml(b.key);
      html.push('<h3 class="le-rules-bucket">' + escHtml(b.label) + ' <code>' + escHtml(b.file) + '</code></h3>');
      (b.rules || []).forEach(function (r) {
        var off = r.enabled ? "" : " le-rule-off";
        var name = escHtml(r.name);
        html.push('<div class="le-rule' + off + '" data-rule="' + name + '">');
        html.push('<div class="le-rule-head"><strong>' + name + "</strong>"
          + ' <span class="le-state">' + escHtml(ruleActionLabel(r)) + "</span>"
          + (r.sends ? ' <span class="le-state le-sends">types the word</span>' : "")
          + (r.enabled ? "" : ' <span class="le-state">disabled</span>')
          + '<button type="button" class="le-btn" data-le-op="set_enabled" data-bucket=' + '"' + bucket
          + '" data-rule="' + name + '" data-enabled="' + (r.enabled ? "0" : "1") + '">'
          + (r.enabled ? "Disable" : "Enable") + "</button></div>");
        html.push('<ul class="le-rule-patterns">');
        (r.match || []).forEach(function (p, i) {
          var pat = escHtml(p);
          html.push("<li><code>" + pat + "</code>"
            + '<button type="button" class="le-btn" data-le-op="edit_pattern" data-bucket="' + bucket
            + '" data-rule="' + name + '" data-index="' + i + '" data-pattern="' + pat + '">Edit</button>'
            + '<button type="button" class="le-btn" data-le-op="remove_pattern" data-bucket="' + bucket
            + '" data-rule="' + name + '" data-index="' + i + '">Remove</button></li>');
        });
        html.push("</ul>");
        html.push('<button type="button" class="le-btn" data-le-op="add_pattern" data-bucket="' + bucket
          + '" data-rule="' + name + '">+ Add pattern</button>');
        html.push("</div>");
      });
    });
    host.innerHTML = html.join("");
  }

  async function loadRules() {
    var host = el("le-rules");
    if (!host) return;
    try {
      var dd = await (await fetch("/api/loop_engine/rules", { cache: "no-store" })).json();
      if (dd && dd.buckets) renderRules(dd);
      else host.innerHTML = '<p class="hint">Could not load rules.</p>';
    } catch (e) {
      host.innerHTML = '<p class="hint">Could not load rules: '
        + String(e.message || e).replace(/</g, "&lt;") + "</p>";
    }
  }

  // ---- Loop Engine PER-CLI SEND BEHAVIOUR (read-only) ---------------------------------------
  // What the engine actually does to a pane, per wired CLI. Rendered from /api/loop_engine's
  // `cli_behaviour`, which the engine derives by running its OWN per-CLI checks (cli_quirks) — so
  // this can never claim a behaviour the engine does not have, and a newly wired CLI appears here
  // on its own. The universal action (type the word, then Enter) is stated once in the section
  // note; each row adds only what is DIFFERENT about that CLI.

  function escHtml(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function renderCliBehaviour(rows) {
    var host = el("le-cli-behaviour");
    if (!host) return;
    if (!rows || !rows.length) {
      host.innerHTML = '<p class="hint">Per-CLI behaviour unavailable.</p>';
      return;
    }
    var html = ['<ul class="le-cli-list">'];
    rows.forEach(function (r) {
      var extra = r.dismiss_key
        ? '<span class="le-cli-tag warn">presses ' + escHtml(r.dismiss_key) + "</span>"
        : (r.arms_through_prompt ? '<span class="le-cli-tag">reads past its prompt</span>' : "");
      html.push('<li class="le-cli-row">'
        + '<span class="le-cli-name">' + escHtml(r.cli) + "</span>"
        + '<span class="le-cli-tag on">types the word</span>'
        + extra
        + '<span class="le-cli-note">' + escHtml(r.note) + "</span>"
        + "</li>");
    });
    html.push("</ul>");
    host.innerHTML = html.join("");
  }

  async function loadCliBehaviour() {
    var host = el("le-cli-behaviour");
    if (!host) return;
    try {
      var dd = await (await fetch("/api/loop_engine", { cache: "no-store" })).json();
      renderCliBehaviour(dd && dd.cli_behaviour);
    } catch (e) {
      host.innerHTML = '<p class="hint">Could not load per-CLI behaviour: '
        + String(e.message || e).replace(/</g, "&lt;") + "</p>";
    }
  }

  // AUTO-SAVE the loop_engine block the instant a control changes (no Save-button needed). Sends the
  // FULL block (preserving enrolled/excluded/allowed_words + revision) and self-heals a stale revision.
  async function saveLoopEngine() {
    var leEn = el("le-enabled");
    if (!leEn) return;
    function block(rev) {
      return Object.assign({}, loopEngine, {
        enabled: leEn.checked,
        auto_enroll: !!(el("le-auto") && el("le-auto").checked),
        auto_enroll_owned: !!(el("le-auto-owned") && el("le-auto-owned").checked),
        dry_run: !!(el("le-dry") && el("le-dry").checked),
        continue_word: (el("le-word") && el("le-word").value) || "continue",
        revision: Number(rev || 0),
      });
    }
    async function post(rev) {
      var rr = await fetch("/api/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ loop_engine: block(rev) }),
      });
      return { rr: rr, dd: await rr.json().catch(function () { return {}; }) };
    }
    setStatus("Saving...");
    try {
      var res = await post(loopEngine.revision);
      if (res.rr.status === 409) {   // another tab / the engine bumped the revision — refetch + retry
        var fresh = await (await fetch("/api/settings", { cache: "no-store" })).json().catch(function () { return {}; });
        res = await post(((((fresh || {}).settings || {}).loop_engine) || {}).revision);
      }
      if (!res.rr.ok || !res.dd.ok) throw new Error(res.dd.error || "save failed");
      loopEngine = (((res.dd.settings) || {}).loop_engine) || loopEngine;   // adopt the bumped revision
      updateLeState();
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }
  function hoursFromSeconds(seconds) { return Number(seconds || 0) / 3600; }
  function secondsFromHours(hours) { return Math.round(Number(hours || 0) * 3600); }
  function secondsFromMinutes(minutes) { return Math.round(Number(minutes || 0) * 60); }
  function fmtSeconds(seconds) {
    var s = Number(seconds || 0);
    var h = s / 3600;
    return String(s) + " seconds (" + h.toFixed(h >= 10 ? 1 : 2) + " hours)";
  }
  function fmtDuration(seconds) {
    var s = Number(seconds || 0);
    if (s < 60) return s + " seconds";
    var minutes = s / 60;
    var hours = minutes / 60;
    return minutes + " minutes (" + hours.toFixed(hours >= 10 ? 1 : 2) + " hours)";
  }

  function setStatus(text, bad) {
    var node = el("settings-status");
    if (!node) return;
    node.textContent = text || "";
    node.className = "hint" + (bad ? " settings-bad" : "");
  }

  // ----------------------------------------------------------- Wavefront — Local Soldier (item 12)
  // Workspace picker (tilde-form + exists badge) and the add/remove custom-commands list. Both persist
  // via POST /api/settings {wavefront:{...}} and apply to the NEXT + Local LLM spawn (running panes are
  // untouched). The store is STRICT on write (empty name/line, bad token, dup => 400), so a bad row
  // surfaces an error and the offending inputs are flagged rather than silently dropped.
  function paintWavefront(data) {
    var wf = (data && data.wavefront) || {};
    var savedWf = (((data && data.settings) || {}).wavefront) || {};
    if (wf.default_workspace_display) wfDefaultWorkspace = wf.default_workspace_display;
    var releaseInput = el("wf-release-jail");
    if (releaseInput) releaseInput.checked = !!savedWf.release_from_jail;
    updateWfReleaseState();
    var wsInput = el("wf-workspace");
    if (wsInput) {
      wsInput.value = savedWf.workspace || "";       // the SAVED value ("" => default); never the username
      wsInput.placeholder = wfDefaultWorkspace;      // default shown greyed when blank
    }
    var ws = wf.workspace || {};
    var badge = el("wf-workspace-badge");
    if (badge) {
      badge.setAttribute("data-state", ws.exists ? "ok" : "bad");
      badge.textContent = (ws.exists ? "✓ exists" : "✗ not found") + (ws.display ? " · " + ws.display : "");
    }
    var src = el("wf-workspace-source");
    if (src) src.textContent = ws.source ? ("source: " + ws.source) : "";
    var envn = el("wf-workspace-env");
    if (envn) envn.textContent = ws.env_override ? "env override active (AGENT_SPAWN_CWD)" : "";
    wfCatalog = wf.exec_catalog || wfCatalog;
    wfSafeDefaults = wf.exec_safe_defaults || wfSafeDefaults;
    wfEscapeFlags = wf.exec_escape_flags || {};
    var confine = el("wf-confine-exec");
    // Containment defaults ON: an older saved block with no key at all must still render as ON.
    if (confine) confine.checked = savedWf.confine_exec_args !== false;
    renderAllowGrid(savedWf.exec_allowlist || [], savedWf.exec_allowlist_released || []);
    renderCommandRows(savedWf.custom_commands || []);
  }

  // ------------------------------------------------- the exec tick-GRID (two-allowlists card)
  // The catalog, the ⚠ escape-class marking and the safe-defaults set all come from the SERVER
  // (holo_army.wavefront.gate.catalog) — this file never decides which commands are dangerous.
  // Rows serialize back to the SAME two string lists the gate already consumes, so an operator's
  // hand-typed pre-card entry survives as a "custom" row with its ticks intact rather than being
  // silently dropped.
  var wfCatalog = [];
  var wfSafeDefaults = [];
  var wfEscapeFlags = {};
  var wfConfirmed = {};      // commands the operator already confirmed once (no nagging afterwards)

  function isEscape(command) {
    for (var i = 0; i < wfCatalog.length; i++) {
      if (wfCatalog[i].command === command) return !!wfCatalog[i].escape_class;
    }
    return !!wfEscapeFlags[command];   // custom entry: server-decided by the same rule
  }

  function renderAllowGrid(inJail, released) {
    var body = el("wf-grid-body");
    if (!body) return;
    body.innerHTML = "";
    var known = {};
    var ordinary = [], escapes = [];
    wfCatalog.forEach(function (e) {
      known[e.command] = true;
      (e.escape_class ? escapes : ordinary).push(e);
    });
    // Any saved entry NOT in the catalog (typed before this card, or hand-edited into the YAML)
    // renders as a marked custom row — never silently discarded.
    var custom = [];
    inJail.concat(released).forEach(function (c) {
      if (!known[c] && custom.indexOf(c) === -1) custom.push(c);
    });
    ordinary.forEach(function (e) { body.appendChild(gridRow(e, inJail, released, false)); });
    if (custom.length) {
      custom.forEach(function (c) {
        body.appendChild(gridRow({ command: c, note: "", escape_class: isEscape(c),
                                   confirm: isEscape(c) }, inJail, released, true));
      });
    }
    if (escapes.length) {
      var sep = document.createElement("tr");
      sep.className = "wf-grid-sep";
      var cell = document.createElement("td");
      cell.colSpan = 3;
      cell.textContent = "⚠ Escape-class — ticking any of these IN JAIL is the same as releasing the soldier, and it also switches OFF workspace containment for that command.";
      sep.appendChild(cell);
      body.appendChild(sep);
      escapes.forEach(function (e) { body.appendChild(gridRow(e, inJail, released, false)); });
    }
    updateWfReleaseState();
  }

  function gridRow(entry, inJail, released, custom) {
    var row = document.createElement("tr");
    row.className = (entry.escape_class ? "wf-escape " : "") + (custom ? "wf-custom" : "");
    row.setAttribute("data-command", entry.command);
    var cmd = document.createElement("td");
    cmd.className = "wf-col-cmd";
    cmd.textContent = (entry.escape_class ? "⚠ " : "") + entry.command;
    if (entry.note) {
      var note = document.createElement("small");
      note.className = "wf-note";
      note.textContent = entry.note;
      cmd.appendChild(note);
    }
    row.appendChild(cmd);
    row.appendChild(tickCell(entry, "jail", inJail.indexOf(entry.command) !== -1));
    row.appendChild(tickCell(entry, "released", released.indexOf(entry.command) !== -1));
    return row;
  }

  function tickCell(entry, column, checked) {
    var td = document.createElement("td");
    td.className = "wf-col-tick";
    var box = document.createElement("input");
    box.type = "checkbox";
    box.checked = !!checked;
    box.setAttribute("data-column", column);
    box.setAttribute("aria-label", entry.command + " — " + (column === "jail" ? "in jail" : "out of jail"));
    box.addEventListener("change", function () {
      // Confirm ONCE on the first tick of an entry that differs in kind, not degree: ⚠ escape-class
      // (ticking it IS releasing) and `rm` (uncontained it cannot be undone). Same weight as the
      // release checkbox's warning; afterwards it stays ticked without nagging.
      if (box.checked && entry.confirm && !wfConfirmed[entry.command]) {
        var msg = entry.escape_class
          ? "⚠ " + entry.command + " is ESCAPE-CLASS.\n\nBecause matching is on leading words, allowing it also allows `" +
            entry.command + " ...anything`. Ticking it " + (column === "jail" ? "IN JAIL is functionally the same as releasing the soldier from jail" : "lifts the ceiling for that command") +
            ", and it bypasses workspace containment (a shell can name any path).\n\nAllow it?"
          : "⚠ " + entry.command + " deletes files.\n\nWith containment ON it can only delete inside the workspace; with containment OFF it cannot be undone.\n\nAllow it?";
        if (!window.confirm(msg)) { box.checked = false; return; }
        wfConfirmed[entry.command] = true;
      }
      updateWfReleaseState();
      saveWavefrontAllowlists();
    });
    td.appendChild(box);
    return td;
  }

  function collectColumn(column) {
    var out = [];
    Array.prototype.forEach.call(
      document.querySelectorAll("#wf-grid-body tr[data-command]"), function (row) {
        var box = row.querySelector('input[data-column="' + column + '"]');
        if (box && box.checked) out.push(row.getAttribute("data-command"));
      });
    return out;
  }

  async function saveWavefrontAllowlists() {
    setStatus("Saving...");
    try {
      var res = await postWavefront({
        exec_allowlist: collectColumn("jail"),
        exec_allowlist_released: collectColumn("released"),
      });
      if (!res.rr.ok || !res.dd.ok) throw new Error(res.dd.error || "save failed");
      paintWavefront(res.dd);
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  async function saveWavefrontConfine() {
    var c = el("wf-confine-exec");
    if (!c) return;
    setStatus("Saving...");
    try {
      var res = await postWavefront({ confine_exec_args: c.checked });
      if (!res.rr.ok || !res.dd.ok) throw new Error(res.dd.error || "save failed");
      paintWavefront(res.dd);
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  // Release-jail card: the checkbox readout mirrors state LIVE — "jailed" (safe default, green) vs
  // "RELEASED" (the risky state, red) — independent of the always-visible ⚠ warning paragraph.
  // Two-allowlists card: the badge must tell the TRUTH. With an ⚠ escape-class command ticked IN
  // JAIL the soldier can already run `bash -c '<anything>'` without approval, so showing a
  // reassuring "jailed" would be a lie — it reads EFFECTIVELY RELEASED instead, and the note below
  // names the offending ticks.
  function updateWfReleaseState() {
    var r = el("wf-release-jail"), rr = el("wf-release-jail-readout");
    var released = !!(r && r.checked);
    var escaped = collectColumn("jail").filter(isEscape);
    if (rr) {
      var effectively = released || escaped.length > 0;
      rr.textContent = released ? "RELEASED" : (escaped.length ? "EFFECTIVELY RELEASED" : "jailed");
      rr.classList.toggle("warn", effectively);
      rr.classList.toggle("on", !effectively);
    }
    var note = el("wf-effective-note");
    if (note) {
      if (!released && escaped.length) {
        note.hidden = false;
        note.textContent = "⚠ " + escaped.join(", ") + " " + (escaped.length > 1 ? "are" : "is") +
          " ticked IN JAIL. Each one can run any command (e.g. `" + escaped[0] +
          " ...`) without approval and ignores workspace containment — the soldier is effectively released even though the box above is unticked.";
      } else {
        note.hidden = true;
        note.textContent = "";
      }
    }
    var cr = el("wf-confine-readout");
    var c = el("wf-confine-exec");
    if (cr) {
      var on = !!(c && c.checked);
      cr.textContent = on ? "on" : "OFF";
      cr.classList.toggle("warn", !on);
      cr.classList.toggle("on", on);
    }
  }

  async function saveWavefrontRelease() {
    var r = el("wf-release-jail");
    if (!r) return;
    setStatus("Saving...");
    try {
      var res = await postWavefront({ release_from_jail: r.checked });
      if (!res.rr.ok || !res.dd.ok) throw new Error(res.dd.error || "save failed");
      paintWavefront(res.dd);
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  // "Tick the safe defaults" — the everyday look-around set, IN JAIL only, ADDITIVE: it never
  // unticks an existing choice, so an operator who already has a list doesn't get it rewritten.
  // Offered as a button precisely because nothing may be ticked by default.
  async function tickSafeDefaults() {
    var wanted = wfSafeDefaults || [];
    if (!wanted.length) { setStatus("no safe-defaults set available", true); return; }
    var merged = collectColumn("jail").slice();
    wanted.forEach(function (c) { if (merged.indexOf(c) === -1) merged.push(c); });
    setStatus("Saving...");
    try {
      var res = await postWavefront({ exec_allowlist: merged });
      if (!res.rr.ok || !res.dd.ok) throw new Error(res.dd.error || "save failed");
      paintWavefront(res.dd);
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  // A command outside the catalog stays reachable: added here it becomes a marked custom ROW, and
  // it is ticked from the grid like any other — the catalog is a convenience, never a ceiling.
  async function addCustomAllowCommand() {
    var input = el("wf-custom-cmd");
    if (!input) return;
    input.classList.remove("wf-bad");
    var cmd = (input.value || "").trim();
    if (!cmd) return;
    var jail = collectColumn("jail");
    var released = collectColumn("released");
    if (jail.indexOf(cmd) !== -1 || released.indexOf(cmd) !== -1) {
      input.value = ""; setStatus("already listed"); return;
    }
    // A new custom row starts UNTICKED in both columns — adding is not ticking. Sending it in the
    // in-jail list would silently grant it, so we tick nothing and just make the row exist; the
    // store only persists ticked entries, so we add it to the in-jail list only after a confirm
    // when it is escape-class... which is exactly the grid's own confirm path. Keep it simple and
    // honest: the row is created locally, unticked, and persists once the operator ticks it.
    var body = el("wf-grid-body");
    if (body) {
      // The server has not classified this brand-new entry yet (it does so on the next paint, from
      // the same catalog.is_escape_class rule). Until then it CONFIRMS on first tick regardless —
      // fail-closed, and no copy of the ⚠ rule lives in this file.
      body.appendChild(gridRow({ command: cmd, note: "", escape_class: false, confirm: true },
                               [], [], true));
    }
    input.value = "";
    setStatus("Added — tick a column to allow it");
  }

  function renderCommandRows(commands) {
    var list = el("wf-commands-list");
    if (!list) return;
    list.innerHTML = "";
    (commands || []).forEach(function (c) { list.appendChild(makeCommandRow(c.name, c.command)); });
    updateCommandsEmpty();
  }

  function updateCommandsEmpty() {
    var list = el("wf-commands-list");
    var empty = el("wf-commands-empty");
    if (empty && list) empty.hidden = list.children.length > 0;
  }

  function makeCommandRow(name, command) {
    var row = document.createElement("div");
    row.className = "wf-cmd-row";
    var slash = document.createElement("span");
    slash.className = "wf-cmd-slash"; slash.textContent = "/";
    var nameWrap = document.createElement("div");
    nameWrap.style.display = "flex"; nameWrap.style.alignItems = "center"; nameWrap.style.gap = "4px";
    var nameInput = document.createElement("input");
    nameInput.className = "wf-cmd-name"; nameInput.type = "text"; nameInput.value = name || "";
    nameInput.placeholder = "name"; nameInput.spellcheck = false; nameInput.autocapitalize = "off";
    nameWrap.appendChild(slash); nameWrap.appendChild(nameInput);
    var cmdInput = document.createElement("input");
    cmdInput.className = "wf-cmd-command"; cmdInput.type = "text"; cmdInput.value = command || "";
    cmdInput.placeholder = "command line to run verbatim"; cmdInput.spellcheck = false;
    var remove = document.createElement("button");
    remove.type = "button"; remove.className = "wf-cmd-remove"; remove.textContent = "Remove";
    remove.addEventListener("click", function () {
      row.parentNode.removeChild(row);
      updateCommandsEmpty();
      saveWavefrontCommands();
    });
    nameInput.addEventListener("change", saveWavefrontCommands);
    cmdInput.addEventListener("change", saveWavefrontCommands);
    row.appendChild(nameWrap); row.appendChild(cmdInput); row.appendChild(remove);
    return row;
  }

  function collectCommands() {
    var rows = Array.prototype.slice.call(document.querySelectorAll("#wf-commands-list .wf-cmd-row"));
    var out = [];
    rows.forEach(function (row) {
      var name = (row.querySelector(".wf-cmd-name") || {}).value || "";
      var command = (row.querySelector(".wf-cmd-command") || {}).value || "";
      name = name.trim(); command = command.trim();
      if (!name && !command) return;   // a freshly-added, still-blank row is not sent (not an error yet)
      out.push({ name: name, command: command, _row: row });
    });
    return out;
  }

  async function postWavefront(payload) {
    var rr = await fetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ wavefront: payload }),
    });
    return { rr: rr, dd: await rr.json().catch(function () { return {}; }) };
  }

  async function saveWavefrontWorkspace() {
    var wsInput = el("wf-workspace");
    if (!wsInput) return;
    setStatus("Saving...");
    try {
      var res = await postWavefront({ workspace: wsInput.value });
      if (!res.rr.ok || !res.dd.ok) throw new Error(res.dd.error || "save failed");
      paintWavefront(res.dd);
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  async function saveWavefrontCommands() {
    var collected = collectCommands();
    // clear prior error flags
    Array.prototype.forEach.call(document.querySelectorAll("#wf-commands-list input"), function (i) {
      i.classList.remove("wf-bad");
    });
    setStatus("Saving...");
    try {
      var res = await postWavefront({ custom_commands: collected.map(function (c) {
        return { name: c.name, command: c.command };
      }) });
      if (!res.rr.ok || !res.dd.ok) {
        // Flag the offending row(s): an empty name/command is the common cause.
        collected.forEach(function (c) {
          if (!c.name && c._row) { var n = c._row.querySelector(".wf-cmd-name"); if (n) n.classList.add("wf-bad"); }
          if (!c.command && c._row) { var m = c._row.querySelector(".wf-cmd-command"); if (m) m.classList.add("wf-bad"); }
        });
        throw new Error(res.dd.error || "save failed");
      }
      paintWavefront(res.dd);
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  function wireWavefront() {
    var releaseInput = el("wf-release-jail");
    if (releaseInput) releaseInput.addEventListener("change", function () {
      updateWfReleaseState(); saveWavefrontRelease();
    });
    var wsInput = el("wf-workspace");
    if (wsInput) wsInput.addEventListener("change", saveWavefrontWorkspace);
    var safe = el("wf-safe-defaults");
    if (safe) safe.addEventListener("click", tickSafeDefaults);
    var customAdd = el("wf-custom-add");
    if (customAdd) customAdd.addEventListener("click", addCustomAllowCommand);
    var customInput = el("wf-custom-cmd");
    if (customInput) customInput.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") { ev.preventDefault(); addCustomAllowCommand(); }
    });
    var confine = el("wf-confine-exec");
    if (confine) confine.addEventListener("change", function () {
      updateWfReleaseState(); saveWavefrontConfine();
    });
    var add = el("wf-add-command");
    if (add) add.addEventListener("click", function () {
      var list = el("wf-commands-list");
      if (!list) return;
      var row = makeCommandRow("", "");
      list.appendChild(row);
      updateCommandsEmpty();
      var n = row.querySelector(".wf-cmd-name"); if (n) n.focus();
    });
  }

  // ------------------------------------------------------ Agent spawn commands
  // The per-CLI spawn-argv editor (Settings → Agent spawn commands): one text box per CLI
  // per lane, saved immediately on change (blur/Enter), applied to the NEXT spawn — the
  // server re-reads the override at spawn time, so no restart and no effect on open panes.
  // Reset clears the override (back to the code default shown as the ghost hint).
  var SPAWN_CMD_DOTS = {   // the + button palette (app.css .btn.new-term[data-agent=...])
    claude: "#e89171", codex: "#5ab4ff", opencode: "#b89cff", qwen: "#b8a8ef",
    antigravity: "#548DEA", kimi: "#7fd1ff", hermes: "#4fd1b5", grok: "#e0a0a0",
  };
  var spawnCmdState = { interactive: {}, autonomous: {} };  // last server view (paint + restore)

  function scRow(kind, name, row) {
    function mk(tag, cls, text) {
      var n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    }
    var wrap = mk("div", "sc-row");
    wrap.dataset.kind = kind; wrap.dataset.name = name;
    var agent = mk("span", "sc-agent");
    var dot = mk("span", "sc-dot");
    dot.style.background = SPAWN_CMD_DOTS[name] || "var(--text-3)";
    agent.appendChild(dot);
    agent.appendChild(document.createTextNode(name));
    var input = mk("input", "sc-cmd");
    input.type = "text";
    input.spellcheck = false;
    input.autocomplete = "off";
    input.value = row.effective || "";
    input.setAttribute("aria-label", kind + " spawn command for " + name);
    input.addEventListener("change", function () { saveSpawnCommand(kind, name, input); });
    var reset = mk("button", "sc-reset", "Reset");
    reset.type = "button";
    reset.title = "clear the override — back to the code default";
    reset.disabled = !row.overridden;
    reset.addEventListener("click", function () { resetSpawnCommand(kind, name); });
    var defHint = mk("span", "sc-note sc-default");
    defHint.hidden = !row.overridden;
    defHint.appendChild(document.createTextNode("default: "));
    defHint.appendChild(mk("code", null, row.default || ""));
    var warn = mk("span", "sc-note sc-warn",
      "⚠ argv[0] differs from the default binary — a wrapper runs as-is (env " +
      name.toUpperCase() + "_BIN still wins)");
    warn.hidden = !row.bin_differs;
    wrap.appendChild(agent); wrap.appendChild(input); wrap.appendChild(reset);
    wrap.appendChild(defHint); wrap.appendChild(warn);
    return wrap;
  }

  function paintSpawnCommands(data) {
    var sc = (data && data.spawn_commands) || {};
    spawnCmdState.interactive = sc.interactive || {};
    spawnCmdState.autonomous = sc.autonomous || {};
    [["interactive", "sc-interactive"], ["autonomous", "sc-autonomous"]].forEach(function (pair) {
      var box = el(pair[1]);
      if (!box) return;
      box.innerHTML = "";
      var rows = spawnCmdState[pair[0]];
      var names = Object.keys(rows);
      if (!names.length) {
        var p = document.createElement("p");
        p.className = "hint";
        p.textContent = "No spawn-command data from the server.";
        box.appendChild(p);
        return;
      }
      names.forEach(function (name) { box.appendChild(scRow(pair[0], name, rows[name])); });
    });
  }

  async function postSpawnCommand(payload) {
    var rr = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ spawn_command: payload }),
    });
    return { rr: rr, dd: await rr.json().catch(function () { return {}; }) };
  }

  async function saveSpawnCommand(kind, name, input) {
    var prev = ((spawnCmdState[kind] || {})[name]) || {};
    if ((input.value || "").trim() === (prev.effective || "")) return;  // no-op edit
    setStatus("Saving...");
    try {
      var res = await postSpawnCommand({ kind: kind, name: name, command: input.value });
      if (!res.rr.ok || !res.dd.ok) throw new Error(res.dd.error || "save failed");
      paint(res.dd);
      setStatus("Saved");
    } catch (e) {
      // The server refused and kept the OLD value — show that value again, not the typo.
      input.value = prev.effective || "";
      setStatus(e.message || "save failed", true);
    }
  }

  async function resetSpawnCommand(kind, name) {
    setStatus("Saving...");
    try {
      var res = await postSpawnCommand({ kind: kind, name: name, reset: true });
      if (!res.rr.ok || !res.dd.ok) throw new Error(res.dd.error || "reset failed");
      paint(res.dd);
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "reset failed", true);
    }
  }

  function paint(data) {
    var effective = (data && data.effective) || {};
    var status = (((data && data.settings) || {}).terminal_status) || {};
    var overrides = (data && data.env_overrides) || {};
    var seconds = effective.crew_all_aboard_timeout_seconds ||
      (((data && data.settings && data.settings.crew) || {}).all_aboard_timeout_seconds);
    var finished = effective.finished_display_seconds || status.finished_display_seconds;
    var longIdle = effective.long_idle_after_seconds || status.long_idle_after_seconds;
    var thinking = effective.thinking_timeout_seconds || status.thinking_timeout_seconds;
    var turnSeconds = effective.crew_turn_timeout_seconds ||
      (((data && data.settings && data.settings.crew) || {}).turn_timeout_seconds);
    el("all-aboard-hours").value = hoursFromSeconds(seconds);
    el("all-aboard-seconds").textContent = fmtSeconds(seconds);
    var turnHours = el("turn-timeout-hours");
    if (turnHours) {
      turnHours.value = hoursFromSeconds(turnSeconds);
      el("turn-timeout-seconds").textContent = fmtSeconds(turnSeconds);
      el("turn-timeout-env").textContent = overrides.crew_turn_timeout ? "env override active" : "";
    }
    el("finished-seconds").value = finished;
    el("finished-readout").textContent = fmtDuration(finished);
    el("long-idle-minutes").value = Number(longIdle || 0) / 60;
    el("long-idle-readout").textContent = fmtDuration(longIdle);
    el("thinking-seconds").value = thinking;
    el("thinking-readout").textContent = fmtDuration(thinking);
    el("settings-path").textContent = data && data.path ? data.path : "";
    el("settings-env").textContent = data && data.env_override ? "env override active" : "";
    el("finished-env").textContent = overrides.finished_display ? "env override active" : "";
    el("long-idle-env").textContent = overrides.long_idle ? "env override active" : "";
    el("thinking-env").textContent = overrides.thinking_timeout ? "env override active" : "";

    // Loop Engine block
    loopEngine = (((data && data.settings) || {}).loop_engine) || {};
    var leEn = el("le-enabled"); if (leEn) leEn.checked = !!loopEngine.enabled;
    var leAuto = el("le-auto"); if (leAuto) leAuto.checked = !!loopEngine.auto_enroll;
    var leOwned = el("le-auto-owned"); if (leOwned) leOwned.checked = !!loopEngine.auto_enroll_owned;
    var leDry = el("le-dry"); if (leDry) leDry.checked = (loopEngine.dry_run !== false);  // default observe
    var leWord = el("le-word");
    if (leWord) {
      var words = loopEngine.allowed_words || ["continue"];
      leWord.innerHTML = "";
      words.forEach(function (w) {
        var o = document.createElement("option");
        o.value = w; o.textContent = w; leWord.appendChild(o);
      });
      leWord.value = loopEngine.continue_word || "continue";
    }
    updateLeState();

    // Holy Center — Local LLM lanes (default ON on missing keys). The saved switch state
    // comes from settings.holy_center; the effective/floor context from data.holy_center.
    var holySaved = (((data && data.settings) || {}).holy_center) || {};
    var holyEff = (data && data.holy_center) || {};
    hcFloor = !!holyEff.env_floor;
    var hcP = el("hc-planning"); if (hcP) hcP.checked = (holySaved.planning_enabled !== false);
    var hcS = el("hc-sending"); if (hcS) hcS.checked = (holySaved.crew_sending_enabled !== false);
    updateHcState();

    // Suite services — "Start voice with the suite" (default ON on a missing key).
    paintStartVoice(((((data || {}).settings) || {}).suite || {}).start_voice !== false);

    // HologramChat: what the desktop Head Station reports about itself + the shared speech
    // settings (the Station shows and edits the same saved values).
    loadStationStatus();
    paintHoloVoice((data || {}).holo_voice);

    // Chat history — Conversation transcript source (default "screen" on missing keys).
    var chatSaved = (((data && data.settings) || {}).chat_history) || {};
    setChatSource(chatSaved.transcript_source === "provider" ? "provider" : "screen");

    // Terminal grid — delivered and saved as one ordinary operator-settings block.
    paintPaneGrid(((((data || {}).settings) || {}).pane_grid) || {});

    // Wavefront — Local Soldier (item 12): workspace picker + custom commands.
    paintWavefront(data);

    // Agent spawn commands — per-CLI spawn argv, interactive + autonomous lanes.
    paintSpawnCommands(data);
  }

  async function load() {
    setStatus("Loading...");
    try {
      var r = await fetch("/api/settings", { cache: "no-store" });
      var d = await r.json();
      if (!r.ok || !d.ok) throw new Error(d.error || "load failed");
      paint(d);
      setStatus("");
    } catch (e) {
      setStatus(e.message || "load failed", true);
    }
  }

  async function save(seconds, finished, longIdle, thinking) {
    setStatus("Saving...");
    try {
      var payload = {
        crew: { all_aboard_timeout_seconds: seconds },
        terminal_status: {
          finished_display_seconds: finished,
          long_idle_after_seconds: longIdle,
          thinking_timeout_seconds: thinking,
        },
      };
      // Read the turn cap straight from its field: every caller of save() then carries it without
      // threading a new argument, and a missing field simply omits the key rather than clobbering
      // the stored value with an undefined.
      var turnHours = el("turn-timeout-hours");
      if (turnHours) payload.crew.turn_timeout_seconds = secondsFromHours(turnHours.value);
      // Include the FULL loop_engine block (preserve enrolled/excluded/allowed_words + revision; the
      // server normalizes, so omitting them would wipe enrollments) with the three edited fields.
      var leEn = el("le-enabled");
      if (leEn) {
        payload.loop_engine = Object.assign({}, loopEngine, {
          enabled: leEn.checked,
          auto_enroll: !!(el("le-auto") && el("le-auto").checked),
          auto_enroll_owned: !!(el("le-auto-owned") && el("le-auto-owned").checked),
          dry_run: !!(el("le-dry") && el("le-dry").checked),
          continue_word: (el("le-word") && el("le-word").value) || "continue",
          revision: Number(loopEngine.revision || 0),
        });
      }
      async function post() {
        var rr = await fetch("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        return { rr: rr, dd: await rr.json().catch(function () { return {}; }) };
      }
      var res = await post();
      // A stale loop_engine revision (the engine / another tab bumped it) returns 409 and would
      // otherwise block the WHOLE save. Refetch the current revision and retry once.
      if (res.rr.status === 409 && payload.loop_engine) {
        var fresh = await (await fetch("/api/settings", { cache: "no-store" })).json().catch(function () { return {}; });
        var freshRev = ((((fresh || {}).settings || {}).loop_engine) || {}).revision;
        payload.loop_engine.revision = Number(freshRev || 0);
        res = await post();
      }
      if (!res.rr.ok || !res.dd.ok) throw new Error(res.dd.error || "save failed");
      paint(res.dd);
      setStatus("Saved");
    } catch (e) {
      setStatus(e.message || "save failed", true);
    }
  }

  // ---------------------------------------------------------------- Status Colors (theme)
  // Inline picker + LIVE PREVIEW. obs_header.js exposes window.ObsTheme and already applied saved
  // colors on load; here we build the editor. The preview boxes consume the SAME state vars, so a
  // color edit recolors them at once — the operator no longer waits for an agent to enter a state
  // to see the chosen colour (the original "only changes when asking goes" gripe).
  function wireTheme() {
    var T = window.ObsTheme;
    var controls = el("theme-controls");
    var preview = el("theme-preview");
    if (!T || !controls || !preview) return;
    function mk(tag, cls, text) {
      var n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    }
    // Sample boxes mirror the real tiles: the Asking swatch reuses the .term-row.asking glow+pulse,
    // the others show their state dot. All consume var(--ask/--proc/--wait/--idle).
    [
      { cls: "s-ask",  label: "Asking — needs you" },
      { cls: "s-proc", label: "Working" },
      { cls: "s-wait", label: "Thinking" },
      { cls: "s-idle", label: "Idle" },
    ].forEach(function (s) {
      var box = mk("div", "theme-swatch " + s.cls);
      box.appendChild(mk("span", "dot"));
      box.appendChild(mk("span", "sw-label", s.label));
      preview.appendChild(box);
    });
    function rebuildInputs() {
      Array.prototype.forEach.call(controls.querySelectorAll("input[type=color]"), function (inp) {
        inp.value = T.cur(inp.dataset.var);
      });
    }
    var pres = mk("div", "set-presets");
    pres.appendChild(mk("div", "set-h", "Preset styles"));
    Object.keys(T.PRESETS).forEach(function (name) {
      var b = mk("button", "set-preset", name); b.type = "button";
      b.addEventListener("click", function () {
        T.write(Object.assign({}, T.PRESETS[name])); T.apply(); rebuildInputs();
      });
      pres.appendChild(b);
    });
    controls.appendChild(pres);
    var rows = mk("div", "set-rows");
    rows.appendChild(mk("div", "set-h", "Custom colors"));
    T.VARS.forEach(function (t) {
      var row = mk("label", "set-row");
      row.appendChild(mk("span", "set-label", t.label));
      var inp = document.createElement("input");
      inp.type = "color"; inp.dataset.var = t.v; inp.value = T.cur(t.v);
      inp.addEventListener("input", function () {
        var o = T.read(); o[t.v] = inp.value; T.write(o);
        document.documentElement.style.setProperty(t.v, inp.value);   // live -> preview recolors
      });
      row.appendChild(inp);
      rows.appendChild(row);
    });
    controls.appendChild(rows);
    var reset = mk("button", "set-reset", "Reset to defaults"); reset.type = "button";
    reset.addEventListener("click", function () { T.write({}); T.apply(); rebuildInputs(); });
    controls.appendChild(reset);
  }

  // ------------------------------------------------------------- HologramChat — speech settings
  // ONE server-owned preference for the desktop app (operator_settings `holo`): speaking engine,
  // transcription engine and hands-free pause. The Station's Settings tab reads and writes the
  // SAME values (POST /api/heads/voice_settings → the same store), so this page polls them and
  // repaints when the Station changed something. Every control AUTO-SAVES; a refused save
  // repaints what is really stored. Nothing is kept in this browser any more: the pre-2026-10-30
  // localStorage keys are imported ONCE (below) and then removed.
  var holoVoice = null;          // last canonical settings seen (from /api/settings)
  var HOLO_LEGACY_KEYS = { tts_engine: "holo_tts_engine", stt_engine: "obs.talk.voiceEngine",
                           silence_ms: "obs.talk.vadSilenceMs" };
  var HOLO_LEGACY_DEAD = ["obs.talk.voiceEngineWarm", "holo_tts_voice"];
  var PROVENANCE_WORDS = { "default": "default", operator: "saved", native: "imported",
                           browser: "imported" };
  var PROVENANCE_TIPS = { "default": "the shipped default", operator: "saved from Settings or the Station",
                          native: "imported once from the Station's old settings file",
                          browser: "imported once from this browser's old settings" };
  function paintHoloVoice(v) {
    if (!v || !v.ok) return;
    holoVoice = v;
    var pairs = [["tts-engine", v.tts_engine, "tts_engine"], ["voice-engine", v.stt_engine || "", "stt_engine"],
                 ["vad-silence", String(v.silence_ms), "silence_ms"]];
    pairs.forEach(function (p) {
      var sel = el(p[0]);
      // a control the operator is using is left alone; it is reconciled on blur (below) and
      // by every later poll — the cached revision never hides a value that was not painted
      if (sel && document.activeElement !== sel && !holoSaving[p[2]]) sel.value = p[1];
      var rd = el(p[0] + "-readout");
      if (rd) {
        var by = ((v.provenance || {})[p[2]]) || "default";
        rd.textContent = PROVENANCE_WORDS[by] || by;
        rd.title = PROVENANCE_TIPS[by] || "";
      }
    });
    var mig = el("holo-voice-migration");
    if (mig) {
      var c = v.conflicts || [];
      mig.hidden = !c.length;
      mig.textContent = c.map(function (x) {
        return "Kept " + x.field + " = " + x.kept + " (" + (PROVENANCE_WORDS[x.kept_from] || x.kept_from) +
          "); an older " + (x.source === "native" ? "Station" : "browser") + " setting " + x.legacy +
          " was not applied.";
      }).join(" ");
    }
  }
  var holoSaving = {};            // field -> true while its own save is in flight
  async function saveHoloVoice(field, value) {
    var body = {}; body[field] = value;
    holoSaving[field] = true;
    setStatus("Saving...");
    try {
      var rr = await fetch("/api/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ holo: body }),
      });
      var dd = await rr.json().catch(function () { return {}; });
      if (!rr.ok || !dd.ok) throw new Error(dd.error || "save failed");
      holoSaving[field] = false;
      paintHoloVoice(dd.holo_voice);
      setStatus("Saved — the desktop app uses it for the next " +
                (field === "tts_engine" ? "reply" : "recording"));
      return true;
    } catch (e) {
      holoSaving[field] = false;
      paintHoloVoice(holoVoice);              // show what is really stored
      setStatus(e.message || "save failed", true);
      return false;
    }
  }
  // One-time import of THIS browser's legacy values. The server applies a value only where the
  // field still holds the shipped default (canonical > Station config > browser), records any
  // conflict, and the keys are removed only after a successful import — never an ongoing
  // second authority.
  function importLegacyHoloVoice() {
    var values = {}, any = false;
    try {
      Object.keys(HOLO_LEGACY_KEYS).forEach(function (k) {
        var raw = localStorage.getItem(HOLO_LEGACY_KEYS[k]);
        if (raw !== null && raw !== "") { values[k] = k === "silence_ms" ? Number(raw) : raw; any = true; }
      });
    } catch (e) { return; }
    if (!any) {
      try { HOLO_LEGACY_DEAD.forEach(function (k) { localStorage.removeItem(k); }); } catch (e) {}
      return;
    }
    fetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ holo_legacy_import: { source: "browser", values: values } }),
    }).then(function (r) { return r.json().then(function (d) { return { ok: r.ok && d.ok, d: d }; }); })
      .then(function (res) {
        if (!res.ok) return;
        try {
          Object.keys(HOLO_LEGACY_KEYS).forEach(function (k) { localStorage.removeItem(HOLO_LEGACY_KEYS[k]); });
          HOLO_LEGACY_DEAD.forEach(function (k) { localStorage.removeItem(k); });
        } catch (e) {}
        paintHoloVoice(res.d.holo_voice);
        var rec = res.d.holo_legacy_import || {};
        var imported = Object.keys(rec.imported || {});
        if (imported.length) setStatus("Moved this browser's old HologramChat " + imported.join(", ") +
                                       " into the shared settings");
      }).catch(function () {});
  }
  // Another surface (the Station) may change the values at any time: re-read them.
  function pollHoloVoice() {
    if (document.hidden) return;
    return fetch("/api/heads/voice_settings", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (v) { if (v && v.ok) paintHoloVoice(v); })
      .catch(function () {});
  }
  var ENGINE_WORDS = { ready: ["Running · ready", "ok"], stopped: ["Installed · stopped", "warn"],
    starting: ["Starting…", "warn"], stopping: ["Stopping…", "warn"], installing: ["Installing…", "warn"], repairing: ["Repairing…", "warn"],
    "not-installed": ["Not installed", "bad"], "assets-missing": ["Model files missing", "bad"],
    "assets-corrupt": ["Model files changed", "bad"], unsupported: ["Unsupported here", "bad"],
    failed: ["Failed", "bad"], cancelling: ["Cancelling…", "warn"], recovering: ["Recovering…", "warn"] };
  var STT_WORDS = { available: "available", "service-down": "installed, service not running",
    "not-installed": "not installed", failed: "cannot run here", checking: "checking…" };
  var ACTION_WORDS = { install: "Install", repair: "Repair", start: "Start", restart: "Restart", stop: "Stop",
    cancel: "Cancel", "validate-legacy": "Validate the old Chatterbox environment" };
  var enginesBusy = false;
  function loadEngines() {
    var box = el("holo-engines");
    if (!box || enginesBusy || document.hidden) return;
    enginesBusy = true;
    return fetch("/api/voice/engines", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) { enginesBusy = false; paintEngines(d); })
      .catch(function (e) { enginesBusy = false; box.textContent = "engine status unavailable: " + (e.message || e); });
  }
  function paintStt(stt) {
    var box = el("stt-status");
    if (!box) return;
    if (!stt || stt.error) { box.textContent = "speech-to-text status unavailable" + (stt && stt.error ? ": " + stt.error : ""); return; }
    var lines = [];
    ["parakeet", "nemotron"].forEach(function (n) {
      var e = (stt.engines || {})[n] || {};
      lines.push((e.label || n) + ": " + (STT_WORDS[e.status] || e.status || "?") +
                 (e.detail ? " — " + e.detail : ""));
    });
    lines.push(stt.effective ? "Next recording: " + ((stt.engines[stt.effective] || {}).label || stt.effective) +
               (stt.note ? " (" + stt.note + ")" : "") : "⚠ " + (stt.note || "speech-to-text is not available"));
    box.textContent = lines.join("\n");
  }
  function paintEngines(d) {
    paintStt(d && d.stt);
    var box = el("holo-engines");
    if (!box) return;
    if (!d || !d.ok) { box.textContent = "engine status unavailable: " + ((d && d.error) || "?"); return; }
    box.textContent = "";
    ["kokoro", "chatterbox"].forEach(function (name) {
      var st = (d.engines || {})[name] || {};
      var card = document.createElement("div");
      card.className = "holo-engine" + (st.selected ? " selected" : "");
      card.dataset.engine = name;
      var head = document.createElement("div"); head.className = "holo-engine-head";
      head.appendChild(document.createTextNode((st.label || name) + (st.selected ? " — selected" : "")));
      var w = ENGINE_WORDS[st.state] || [st.state || "?", "warn"];
      var chip = document.createElement("span"); chip.className = "holo-chip " + w[1]; chip.textContent = w[0];
      head.appendChild(chip);
      if (st.device) { var dv = document.createElement("span"); dv.className = "holo-chip"; dv.textContent = st.device; head.appendChild(dv); }
      card.appendChild(head);
      var lines = (st.detail || []).slice();
      if (st.state === "not-installed" || st.state === "assets-missing") lines.push("Needs " + st.needs + ".");
      if (st.selected && st.state === "stopped") lines.push("Selected, but not running: heads cannot speak with it until it is started.");
      if (st.shared_role) lines.push(st.shared_role);
      var leg = st.legacy || {};
      if (leg.present && !leg.in_use) lines.push("An older Chatterbox environment exists at " + leg.path +
        ". It is not used and never deleted. Validate it before any reuse; " + leg.how_to_reuse + ".");
      var job = st.job || {};
      if (job.phase === "recovery" && (job.state === "running" || job.state === "cancelling")) {
        lines.push(job.action + " recovery " + (job.recovery_step || 1) + "/" + (job.recovery_steps || []).length + " — " +
                   ((job.recovery_steps || [])[Math.max(0, (job.recovery_step || 1) - 1)] || ""));
      } else if (job.state === "cancelling") {
        lines.push(job.action + ": cancel requested at step " + (job.step || 0) + "/" + (job.steps || []).length);
      } else if (job.state === "queued" || job.state === "running") {
        lines.push(job.action + ": step " + job.step + "/" + (job.steps || []).length + " — " +
                   ((job.steps || [])[Math.max(0, (job.step || 1) - 1)] || ""));
      } else if (job.state === "failed" || job.state === "cancelled") {
        // the readiness detail above already says it, unless the engine has recovered since
        if ((st.detail || []).join("\n").indexOf(job.error) < 0) lines.push("Last " + job.action + ": " + job.error);
      } else if (job.state === "succeeded") {
        lines.push("Last " + job.action + " succeeded.");
      }
      var det = document.createElement("div"); det.className = "holo-engine-detail"; det.textContent = lines.join("\n");
      card.appendChild(det);
      var acts = document.createElement("div"); acts.className = "holo-engine-actions";
      (st.actions || []).forEach(function (a) {
        var b = document.createElement("button"); b.type = "button"; b.className = "btn";
        b.dataset.engine = name; b.dataset.action = a;
        b.textContent = (ACTION_WORDS[a] || a) + (a === "cancel" || a === "validate-legacy" ? "" : " " + (st.label || name));
        acts.appendChild(b);
      });
      card.appendChild(acts);
      if (job.log_tail && job.state !== "succeeded") {
        // column-reverse box: it opens scrolled to the NEWEST lines (e.g. recovery), even
        // when painted while its section is still collapsed
        var pre = document.createElement("pre"); pre.className = "holo-engine-log";
        var txt = document.createElement("div"); txt.textContent = job.log_tail;
        pre.appendChild(txt);
        card.appendChild(pre);
      }
      box.appendChild(card);
    });
  }
  function engineAction(engine, action) {
    var verb = ACTION_WORDS[action] || action;
    if (action === "install" || action === "repair") {
      var note = engine === "kokoro"
        ? " The voice sidecar (speech-to-text too) is stopped while it installs."
        : " This downloads several GB the first time.";
      setStatus(verb + " " + engine + " started." + note);
    }
    fetch("/api/voice/engines/" + encodeURIComponent(engine) + "/" + encodeURIComponent(action), {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    }).then(function (r) { return r.json().then(function (d) { return { ok: r.ok && d.ok, d: d }; }); })
      .then(function (res) {
        if (!res.ok) setStatus((res.d && res.d.error) || (verb + " refused"), true);
        else if (!res.d.created) setStatus("Already running — showing its progress");
        loadEngines();
      }).catch(function (e) { setStatus(e.message || "request failed", true); });
  }
  function wireHoloVoice() {
    var tts = el("tts-engine"), stt = el("voice-engine"), vad = el("vad-silence");
    if (!tts) return;
    tts.addEventListener("change", async function () {
      var want = tts.value;
      if (await saveHoloVoice("tts_engine", want)) {
        // an installed-but-stopped engine is started by this explicit choice; a missing one
        // only shows what Install needs (never an automatic install)
        fetch("/api/voice/engines", { cache: "no-store" }).then(function (r) { return r.json(); })
          .then(function (d) {
            var st = ((d || {}).engines || {})[want] || {};
            if (st.state === "stopped" && (st.actions || []).indexOf("start") >= 0) engineAction(want, "start");
            else paintEngines(d);
          }).catch(function () {});
      }
    });
    // leaving a control without changing it shows whatever the other surface saved meanwhile
    [tts, stt, vad].forEach(function (sel) {
      if (sel) sel.addEventListener("blur", function () { setTimeout(function () { paintHoloVoice(holoVoice); }, 0); });
    });
    if (stt) stt.addEventListener("change", function () { saveHoloVoice("stt_engine", stt.value); });
    if (vad) vad.addEventListener("change", function () { saveHoloVoice("silence_ms", Number(vad.value)); });
    var box = el("holo-engines");
    if (box) box.addEventListener("click", function (ev) {
      var b = ev.target.closest("button[data-action]");
      if (b) engineAction(b.dataset.engine, b.dataset.action);
    });
    importLegacyHoloVoice();
    awaitedEvery(loadEngines, 4000, true);
    awaitedEvery(pollHoloVoice, 5000);
  }

  // -------------------------------------------------------------- Crew Train defaults
  // The role_defaults table is EDITABLE (agent/model/effort selectors, mirroring the
  // /train ⚙ LOADOUT selectors) + a [Save defaults] button that POSTs the whole block.
  // The per-agent switch-surface table stays read-only (probed reality, not a preference).
  // Fetched fresh (no caching) so an edit to the config shows up on next page load.
  var ROLE_ORDER = ["SU", "CO", "AU"];
  var ctdAgents = {};       // name -> {models:[], efforts:[]} — the real switch surface
  var ctdPending = {};      // role -> {agent, model, effort} — the in-progress edit
  var ctdAuto = "auto";

  function ctdOptions(agent, key) {
    var a = ctdAgents[agent] || {};
    var list = a[key] || [];
    // Same shortlist rule as the board's picker: stars narrow the MODEL list, no stars = everything.
    if (key !== "models") return list;
    var favs = a.favorites || [];
    if (!favs.length) return list;
    var keep = list.filter(function (m) { return favs.indexOf(m) >= 0; });
    return keep.length ? keep : list;
  }

  // One role row's Model/Effort <select>s depend on the row's currently-picked agent —
  // rebuilding them in place (agent switch resets both to auto, same as the board).
  function ctdBuildSelect(role, field, options, cur) {
    var sel = document.createElement("select");
    sel.className = "ctd-sel ctd-sel-" + field;
    sel.setAttribute("data-role", role);
    sel.setAttribute("data-field", field);
    if (field !== "agent") {
      var oAuto = document.createElement("option");
      oAuto.value = ctdAuto; oAuto.textContent = ctdAuto;
      if (cur === ctdAuto) oAuto.selected = true;
      sel.appendChild(oAuto);
    }
    options.forEach(function (m) {
      var o = document.createElement("option");
      o.value = m; o.textContent = m;
      if (cur === m) o.selected = true;
      sel.appendChild(o);
    });
    return sel;
  }

  function ctdRenderRow(role) {
    var row = el("ctd-row-" + role);
    if (!row) return;
    var cells = row.querySelectorAll("td");
    var lo = ctdPending[role] || {};
    var agentNames = Object.keys(ctdAgents).sort();

    var agentSel = ctdBuildSelect(role, "agent", agentNames, lo.agent);
    var modelSel = ctdBuildSelect(role, "model", ctdOptions(lo.agent, "models"), lo.model);
    var effortSel = ctdBuildSelect(role, "effort", ctdOptions(lo.agent, "efforts"), lo.effort);

    agentSel.addEventListener("change", function () {
      ctdPending[role] = { agent: agentSel.value, model: ctdAuto, effort: ctdAuto };
      ctdRenderRow(role);
    });
    modelSel.addEventListener("change", function () {
      ctdPending[role] = Object.assign({}, ctdPending[role], { model: modelSel.value });
    });
    effortSel.addEventListener("change", function () {
      ctdPending[role] = Object.assign({}, ctdPending[role], { effort: effortSel.value });
    });

    cells[1].innerHTML = ""; cells[1].appendChild(agentSel);
    cells[2].innerHTML = ""; cells[2].appendChild(modelSel);
    cells[3].innerHTML = ""; cells[3].appendChild(effortSel);
  }

  function ctdSetStatus(text, bad) {
    var node = el("ctd-save-status");
    if (!node) return;
    node.textContent = text || "";
    node.className = "hint" + (bad ? " settings-bad" : "");
  }

  function ctdPaintRoleTable() {
    var roleBody = el("ctd-role-tbody");
    if (!roleBody) return;
    roleBody.innerHTML = ROLE_ORDER.map(function (role) {
      return "<tr id=\"ctd-row-" + role + "\"><td><span class=\"ctd-role-name\">" + role + "</span></td><td></td><td></td><td></td></tr>";
    }).join("");
    ROLE_ORDER.forEach(ctdRenderRow);
  }

  function ctdSaveDefaults() {
    var body = {};
    ROLE_ORDER.forEach(function (role) { body[role] = ctdPending[role]; });
    ctdSetStatus("Saving...");
    fetch("/api/train/agent_config/role_defaults", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
      .then(function (res) {
        if (!res.r.ok || !res.d.ok) throw new Error(res.d.error || "save failed");
        ctdAuto = res.d.auto || ctdAuto;
        ctdAgents = res.d.agents || ctdAgents;
        ROLE_ORDER.forEach(function (role) { ctdPending[role] = (res.d.role_defaults || {})[role] || ctdPending[role]; });
        ctdPaintRoleTable();
        ctdSetStatus("Saved");
      })
      .catch(function (e) { ctdSetStatus(e.message || "save failed", true); });
  }

  // T3 AUTO-FEED toggle — a plain boolean, AUTO-SAVE on change (mirrors the Loop Engine /
  // Holy Center checkbox pattern: no Save button, the "on/off" pill reflects the checkbox
  // the instant it's clicked, POST persists it to crew_train.autofeed).
  function ctdUpdateAutofeedState() {
    var cb = el("ctd-autofeed"), readout = el("ctd-autofeed-readout");
    if (!readout) return;
    var on = !!(cb && cb.checked);
    readout.textContent = on ? "on" : "off";
    readout.classList.toggle("on", on);
  }
  function ctdSaveAutofeed() {
    var cb = el("ctd-autofeed");
    if (!cb) return;
    fetch("/api/train/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ autofeed: cb.checked }),
    }).then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
      .then(function (res) {
        if (!res.r.ok || !res.d.ok) throw new Error(res.d.error || "save failed");
        cb.checked = !!res.d.autofeed;
        ctdUpdateAutofeedState();
      })
      .catch(function (e) {
        cb.checked = !cb.checked;              // save failed — revert the visible toggle
        ctdUpdateAutofeedState();
        ctdSetStatus("Auto-feed save failed: " + e.message, true);
      });
  }
  function ctdWireAutofeed() {
    var cb = el("ctd-autofeed");
    if (!cb) return;
    fetch("/api/train/settings", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) { cb.checked = !!(d && d.autofeed); ctdUpdateAutofeedState(); })
      .catch(function () { ctdUpdateAutofeedState(); });
    cb.addEventListener("change", function () { ctdUpdateAutofeedState(); ctdSaveAutofeed(); });
  }

  // T4b PANE AUTOCLOSE toggle + its DELAY (minutes after SHIPPED) — same auto-save-on-change
  // pattern as autofeed. The delay exists because an instant close races the supervisor's own
  // merge+push; the number input is inert (disabled) while autoclose itself is OFF.
  var CTD_AUTOCLOSE_DELAY_DEFAULT = 15, CTD_AUTOCLOSE_DELAY_MAX = 1440;
  var ctdAutocloseDelaySaved = CTD_AUTOCLOSE_DELAY_DEFAULT;   // last value the server confirmed
  function ctdClampDelay(v) {
    var n = parseInt(v, 10);
    if (isNaN(n)) return CTD_AUTOCLOSE_DELAY_DEFAULT;         // garbage ⇒ the default, never 0
    return Math.max(0, Math.min(CTD_AUTOCLOSE_DELAY_MAX, n));
  }
  function ctdUpdateAutocloseState() {
    var cb = el("ctd-autoclose"), readout = el("ctd-autoclose-readout");
    var on = !!(cb && cb.checked);
    if (readout) {
      readout.textContent = on ? "on" : "off";
      readout.classList.toggle("on", on);
    }
    var num = el("ctd-autoclose-delay"), delayReadout = el("ctd-autoclose-delay-readout");
    if (num) num.disabled = !on;                              // no delay to set while OFF
    if (delayReadout && num) delayReadout.textContent = String(ctdClampDelay(num.value));
  }
  function ctdSaveAutoclose(body, label) {
    fetch("/api/train/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
      .then(function (res) {
        if (!res.r.ok || !res.d.ok) throw new Error(res.d.error || "save failed");
        var cb = el("ctd-autoclose"), num = el("ctd-autoclose-delay");
        if (cb && "autoclose_panes" in res.d) cb.checked = !!res.d.autoclose_panes;
        if (num && "autoclose_delay_minutes" in res.d) {
          // Snap to what the server STORED (it clamps) — never show a delay that isn't in force.
          ctdAutocloseDelaySaved = res.d.autoclose_delay_minutes;
          num.value = String(ctdAutocloseDelaySaved);
        }
        ctdUpdateAutocloseState();
      })
      .catch(function (e) {
        var cb = el("ctd-autoclose"), num = el("ctd-autoclose-delay");
        if ("autoclose_panes" in body && cb) cb.checked = !cb.checked;   // revert the toggle
        if ("autoclose_delay_minutes" in body && num) num.value = String(ctdAutocloseDelaySaved);
        ctdUpdateAutocloseState();
        ctdSetStatus(label + " save failed: " + e.message, true);
      });
  }
  function ctdWireAutoclose() {
    var cb = el("ctd-autoclose"), num = el("ctd-autoclose-delay");
    if (!cb && !num) return;
    fetch("/api/train/settings", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) {
        if (cb) cb.checked = !!(d && d.autoclose_panes);
        if (num && d && typeof d.autoclose_delay_minutes === "number") {
          ctdAutocloseDelaySaved = d.autoclose_delay_minutes;
          num.value = String(ctdAutocloseDelaySaved);
        }
        ctdUpdateAutocloseState();
      })
      .catch(function () { ctdUpdateAutocloseState(); });
    if (cb) {
      cb.addEventListener("change", function () {
        ctdUpdateAutocloseState();
        ctdSaveAutoclose({ autoclose_panes: cb.checked }, "Pane autoclose");
      });
    }
    if (num) {
      num.addEventListener("change", function () {
        num.value = String(ctdClampDelay(num.value));         // snap before the round-trip
        ctdUpdateAutocloseState();
        ctdSaveAutoclose({ autoclose_delay_minutes: parseInt(num.value, 10) },
                         "Pane autoclose delay");
      });
      num.addEventListener("input", ctdUpdateAutocloseState); // live hint text while typing
    }
  }

  // Backup coder: how many times back to the coder before a card with a CO2 moves to it.
  function ctdWireCoderSwitch() {
    var num = el("ctd-coder-switch-after");
    if (!num) return;
    var saved = 2;
    function clamp(v) {
      var n = parseInt(v, 10);
      return isNaN(n) ? saved : Math.min(5, Math.max(1, n));
    }
    fetch("/api/train/settings", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && typeof d.coder_switch_after === "number") {
          saved = d.coder_switch_after;
          num.value = String(saved);
        }
      })
      .catch(function () {});
    num.addEventListener("change", function () {
      num.value = String(clamp(num.value));
      fetch("/api/train/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ coder_switch_after: parseInt(num.value, 10) }),
      }).then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
        .then(function (res) {
          if (!res.r.ok || !res.d.ok) throw new Error(res.d.error || "save failed");
          saved = res.d.coder_switch_after;
          num.value = String(saved);
        })
        .catch(function (e) {
          num.value = String(saved);
          ctdSetStatus("Backup coder save failed: " + e.message, true);
        });
    });
  }

  // T5 MERGE ON PASS / PUSH ON MERGE toggles — auto-save on change, like autofeed.
  // Push does nothing while Merge is OFF.
  //
  // SET-02: the page must never show Push differently from what the SERVER holds. It used to
  // untick Push on screen whenever Merge was off, before the Merge save could see it, so the
  // server kept push_on_merge=true and re-ticking Merge armed a push the page showed as OFF;
  // a push set by `trainctl` while Merge was off was hidden on load the same way. So:
  //  * the Push box shows the stored value even while Merge is off ("on once Merge is on"),
  //    and stays clickable then, so a stored push can be unticked without arming it first;
  //  * turning Merge OFF here sends push_on_merge=false in the SAME save;
  //  * after every save (ok or failed) and on window focus, both boxes are re-read from the
  //    server. Only the newest read counts, and only once no save is in flight (the last
  //    save's answer starts the next read), so the boxes end on the server's values whatever
  //    order answers arrive in, and whatever trainctl or another tab changed meanwhile.
  var ctdMpGen = 0, ctdMpInflight = 0;
  function ctdUpdateMergePushState() {
    var mergeCb = el("ctd-merge-on-pass"), pushCb = el("ctd-push-on-merge");
    var mergeReadout = el("ctd-merge-on-pass-readout"), pushReadout = el("ctd-push-on-merge-readout");
    var mergeOn = !!(mergeCb && mergeCb.checked);
    var pushStored = !!(pushCb && pushCb.checked);
    if (mergeReadout) {
      mergeReadout.textContent = mergeOn ? "on" : "off";
      mergeReadout.classList.toggle("on", mergeOn);
    }
    if (pushCb) pushCb.disabled = !mergeOn && !pushStored;
    if (pushReadout) {
      var pushOn = mergeOn && pushStored;
      pushReadout.textContent = mergeOn ? (pushOn ? "on" : "off")
        : (pushStored ? "on once Merge is on" : "needs Merge on");
      pushReadout.classList.toggle("on", pushOn);
    }
  }
  function ctdSyncMergePush() {
    var mergeCb = el("ctd-merge-on-pass"), pushCb = el("ctd-push-on-merge");
    if (!mergeCb && !pushCb) return;
    var gen = ++ctdMpGen;
    fetch("/api/train/settings", { cache: "no-store" })
      .then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
      .then(function (res) {
        if (gen !== ctdMpGen || ctdMpInflight > 0) return;   // a newer read or a save owns the boxes
        if (!res.r.ok || !res.d || !res.d.ok) throw new Error((res.d && res.d.error) || "read failed");
        if (mergeCb) mergeCb.checked = !!res.d.merge_on_pass;
        if (pushCb) pushCb.checked = !!res.d.push_on_merge;
        ctdUpdateMergePushState();
      })
      .catch(function (e) {
        if (gen !== ctdMpGen || ctdMpInflight > 0) return;
        ["ctd-merge-on-pass-readout", "ctd-push-on-merge-readout"].forEach(function (id) {
          var r = el(id);
          if (r) { r.textContent = "unknown"; r.classList.toggle("on", false); }
        });
        ctdSetStatus("Could not read Merge/Push from the server (" + e.message
          + ") — the switches may be wrong; reload the page.", true);
      });
  }
  function ctdSaveMergePush(payload, label, rollback) {
    // A read already on its way may predate this save: it lands while this save is in flight
    // (ignored) or after the read this save starts when it ends (outdated), never in between.
    ctdMpInflight++;
    fetch("/api/train/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }).then(function (r) { return r.json().then(function (d) { return { r: r, d: d }; }); })
      .then(function (res) {
        if (!res.r.ok || !res.d || !res.d.ok) throw new Error((res.d && res.d.error) || "save failed");
      })
      .catch(function (e) {
        rollback();
        ctdUpdateMergePushState();
        ctdSetStatus(label + " save failed: " + e.message, true);
      })
      .then(function () {
        ctdMpInflight--;
        if (ctdMpInflight === 0) ctdSyncMergePush();
      });
  }
  function ctdWireMergePush() {
    var mergeCb = el("ctd-merge-on-pass"), pushCb = el("ctd-push-on-merge");
    if (!mergeCb && !pushCb) return;
    ctdUpdateMergePushState();
    ctdSyncMergePush();
    if (mergeCb) mergeCb.addEventListener("change", function () {
      var mergeNow = mergeCb.checked, pushBefore = !!(pushCb && pushCb.checked);
      var payload = { merge_on_pass: mergeNow };
      if (!mergeNow) {         // Merge OFF clears Push in the same save: no inert push left armed
        payload.push_on_merge = false;
        if (pushCb) pushCb.checked = false;
      }
      ctdUpdateMergePushState();
      ctdSaveMergePush(payload, "Merge on pass", function () {
        mergeCb.checked = !mergeNow;
        if (pushCb) pushCb.checked = pushBefore;
      });
    });
    if (pushCb) pushCb.addEventListener("change", function () {
      var pushNow = pushCb.checked;
      ctdUpdateMergePushState();
      ctdSaveMergePush({ push_on_merge: pushNow }, "Push on merge", function () { pushCb.checked = !pushNow; });
    });
    // Back from a terminal where `trainctl settings` may have changed them: read them again.
    if (typeof window !== "undefined" && window.addEventListener) window.addEventListener("focus", ctdSyncMergePush);
  }

  function wireCrewTrainDefaults() {
    var roleBody = el("ctd-role-tbody");
    ctdWireAutofeed();
    ctdWireAutoclose();
    ctdWireCoderSwitch();
    ctdWireMergePush();
    if (!roleBody) return;
    fetch("/api/train/agent_config", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) {
        ctdAuto = d.auto || "auto";
        ctdAgents = d.agents || {};
        var defaults = d.role_defaults || {};
        ROLE_ORDER.forEach(function (role) { ctdPending[role] = Object.assign({}, defaults[role]); });
        ctdPaintRoleTable();
        // the per-agent catalog is rendered ONCE, by the calibration table (shared view) —
        // the old duplicate "Per-agent switch surface" table is gone.
      })
      .catch(function () {
        roleBody.innerHTML = '<tr><td colspan="4" class="hint settings-bad">Failed to load</td></tr>';
      });
    var saveBtn = el("ctd-save-btn");
    if (saveBtn) saveBtn.addEventListener("click", ctdSaveDefaults);
  }

  // -------------------------------------------------- Crew Train — agent calibration
  // Per-agent rows (agent · models · efforts · calibrated_at · [Calibrate]). Calibrate POSTs
  // /api/train/calibrate/<agent>, which re-probes that CLI's real /model + /effort surface and
  // writes it into agent_config.json (a parse failure stores nothing). One at a time: ALL buttons
  // are disabled while a run is in flight. The last result/error shows inline under the table.
  // Model/effort ids come from a CLI's own picker, so treat them as untrusted text in HTML.
  function ctcEsc(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function ctcPills(list, ctx) {
    ctx = ctx || {};
    return list.map(function (v) {
      var isFree = ctx.free && ctx.free[v];
      var isFav = ctx.fav && ctx.fav[v];
      var cls = "ctd-pill" + (isFree ? " ctd-pill-free" : "") + (isFav ? " ctd-pill-fav" : "");
      if (!ctx.agent) return '<span class="' + cls + '">' + ctcEsc(v) + "</span>";
      // a model pill is a STAR TOGGLE: starring any model narrows the train's model pickers to the
      // starred ones; starring none leaves them showing the whole catalog (the default).
      return '<button type="button" class="' + cls + ' ctc-fav" data-agent="' + ctcEsc(ctx.agent)
        + '" data-model="' + ctcEsc(v) + '" aria-pressed="' + (isFav ? "true" : "false")
        + '" title="' + (isFav ? "shown in the train model picker — click to unstar"
                               : "click to show only starred models in the train model picker")
        + (isFree ? " · free, no provider key needed" : "") + '">'
        + (isFav ? "★ " : "") + ctcEsc(v) + "</button>";
    }).join("");
  }

  // Which of an agent's models run WITHOUT a provider key. Two sources, unioned: what the probe
  // captured (opencode's "Free" price column → observed.free) and the NAME itself — every catalog
  // that marks free models does it in the name ("MiMo V2.5 Free", "Hy3 Free"), and a name is
  // readable even for an agent whose probe stores no evidence.
  function ctcFreeSet(a) {
    var set = {};
    var any = false;
    ((a && a.observed && a.observed.free) || []).forEach(function (n) { set[n] = true; any = true; });
    ((a && a.models) || []).forEach(function (n) {
      if (/(^|[\s\-_(])free\b/i.test(String(n))) { set[n] = true; any = true; }
    });
    return any ? set : null;
  }

  function ctcFavSet(a) {
    var favs = (a && a.favorites) || [];
    if (!favs.length) return null;
    var set = {};
    favs.forEach(function (n) { set[n] = true; });
    return set;
  }

  function ctcSummary(list, ctx) {
    if (!list || !list.length) return '<span class="ctd-auto">auto only</span>';
    var freeSet = ctx && ctx.free;
    // Cap the pills: opencode's catalog alone is 100+ models — rendering them all drowns the
    // table. Show the first few, then a "+N more" TOGGLE that expands THIS row's remainder in
    // place. It used to be a title tooltip, which reads as un-pressable and showed nothing on a
    // click; the rest of the list now lives in a sibling span the toggle unhides.
    // FREE FIRST inside the visible cap: with 108 opencode ids and ~20 usable ones, an alphabetical
    // first-six is six models the operator cannot run. The full list keeps its captured order.
    if (freeSet) {
      list = list.slice().sort(function (a, b) {
        return (freeSet[b] ? 1 : 0) - (freeSet[a] ? 1 : 0);
      });
    }
    // STARRED FIRST, then free: the visible six should be the ones the operator actually uses.
    if (ctx && ctx.fav) {
      list = list.slice().sort(function (a, b) {
        return (ctx.fav[b] ? 1 : 0) - (ctx.fav[a] ? 1 : 0);
      });
    }
    var MAX = 6;
    var shown = ctcPills(list.slice(0, MAX), ctx);
    if (list.length > MAX) {
      var rest = list.slice(MAX);
      shown += '<span class="ctc-extra" hidden>' + ctcPills(rest, ctx) + "</span>"
        + '<button type="button" class="ctd-pill ctd-pill-more ctc-more"'
        + ' data-count="' + rest.length + '" aria-expanded="false">+' + rest.length + " more</button>";
    }
    return shown;
  }

  // ONE delegated handler on the table: re-rendering rows (every calibrate repaints them) must not
  // lose the toggles, and each button only ever touches the .ctc-extra in its OWN cell.
  function ctcWireMoreToggles() {
    var tbody = el("ctc-tbody");
    if (!tbody || tbody.dataset.moreWired === "1") return;
    tbody.dataset.moreWired = "1";
    tbody.addEventListener("click", function (ev) {
      var fav = ev.target && ev.target.closest ? ev.target.closest(".ctc-fav") : null;
      if (fav) { ev.preventDefault(); ctcToggleFavorite(fav); return; }
      var btn = ev.target && ev.target.closest ? ev.target.closest(".ctc-more") : null;
      if (!btn) return;
      ev.preventDefault();
      var extra = btn.previousElementSibling;
      if (!extra || !extra.classList.contains("ctc-extra")) return;
      var open = extra.hidden;
      extra.hidden = !open;
      btn.setAttribute("aria-expanded", open ? "true" : "false");
      btn.textContent = open ? "show less" : "+" + btn.getAttribute("data-count") + " more";
    });
  }

  var ctcLog = [];        // "calibrate all" accumulates one line per agent; single runs replace it

  // Star/unstar ONE model, then persist that agent's whole shortlist. Optimistic in the DOM (the
  // click has to feel instant on a 108-pill row) and repainted from the server's answer, so a
  // rejected write cannot leave a star showing.
  var ctcAgentsCache = {};

  async function ctcToggleFavorite(btn) {
    var agent = btn.getAttribute("data-agent");
    var model = btn.getAttribute("data-model");
    if (!agent || !model) return;
    var current = ((ctcAgentsCache[agent] || {}).favorites || []).slice();
    var i = current.indexOf(model);
    if (i >= 0) current.splice(i, 1); else current.push(model);
    btn.classList.toggle("ctd-pill-fav");
    try {
      var r = await fetch("/api/train/agent_config/favorites", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agent: agent, models: current }),
      });
      var d = await r.json().catch(function () { return {}; });
      if (!r.ok) { ctcResult(agent + ": " + (d.error || "could not save favourites"), true); }
      else {
        ctcResult(current.length
          ? agent + ": " + current.length + " starred — the train model pickers show only these."
          : agent + ": no favourites — the train model pickers show the whole catalog.");
      }
    } catch (e) {
      ctcResult(agent + ": " + (e.message || "could not save favourites"), true);
    }
    ctcLoad();     // repaint from the server, never from the optimistic DOM
  }

  function ctcResult(text, bad) {
    var node = el("ctc-result");
    if (!node) return;
    ctcLog = [];
    node.hidden = !text;
    node.textContent = text || "";
    node.className = "hint ctc-log" + (bad ? " settings-bad" : "");
  }

  // Append one line and keep every earlier line on screen — a sequential run must show WHICH agent
  // failed and why, not just the last outcome. `bad` only tints the panel once something failed.
  function ctcAppend(text, bad) {
    var node = el("ctc-result");
    if (!node) return;
    ctcLog.push(text);
    node.hidden = false;
    node.textContent = ctcLog.join("\n");
    if (bad) node.className = "hint ctc-log settings-bad";
    node.scrollTop = node.scrollHeight;
  }

  function ctcSetBusy(busy) {
    Array.prototype.forEach.call(document.querySelectorAll(".ctc-btn"), function (b) {
      b.disabled = busy;
    });
    var all = el("ctc-all-btn");
    if (all) all.disabled = busy;
  }

  function ctcRender(agents) {
    var tbody = el("ctc-tbody");
    if (!tbody) return;
    var names = Object.keys(agents || {}).sort();
    tbody.innerHTML = names.length ? names.map(function (name) {
      var a = agents[name] || {};
      var when = a.calibrated_at
        ? '<span class="ctd-pill">' + ctcEsc(a.calibrated_at) + "</span>"
        : '<span class="ctd-auto">never</span>';
      var ctx = { agent: name, free: ctcFreeSet(a), fav: ctcFavSet(a) };
      return '<tr><td><span class="ctd-agent-name">' + ctcEsc(name) + "</span></td>"
        + "<td>" + ctcSummary(a.models, ctx) + "</td>"
        + "<td>" + ctcSummary(a.efforts) + "</td>"
        + "<td>" + when + "</td>"
        + '<td><button type="button" class="btn ctc-btn" data-agent="' + ctcEsc(name) + '">Calibrate</button></td></tr>';
    }).join("") : '<tr><td colspan="5" class="hint">No agents configured</td></tr>';
    Array.prototype.forEach.call(tbody.querySelectorAll(".ctc-btn"), function (btn) {
      btn.addEventListener("click", function () { ctcCalibrate(btn.getAttribute("data-agent")); });
    });
  }

  function ctcLoad() {
    fetch("/api/train/agent_config", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) { ctcAgentsCache = d.agents || {}; ctcRender(ctcAgentsCache); })
      .catch(function () {
        var tbody = el("ctc-tbody");
        if (tbody) tbody.innerHTML = '<tr><td colspan="5" class="hint settings-bad">Failed to load</td></tr>';
      });
  }

  // ONE agent, as a promise that NEVER rejects — it resolves {ok, line}. Both the per-row button
  // and the sequential "Calibrate all" run go through this, so a failure reads identically either
  // way and one bad agent can be skipped without unwinding the caller.
  function ctcRunOne(agent) {
    return fetch("/api/train/calibrate/" + encodeURIComponent(agent), { method: "POST" })
      .then(function (r) {
        return r.json().then(function (d) { return { r: r, d: d }; },
                             function () { return { r: r, d: {} }; });   // non-JSON body (502/proxy)
      })
      .then(function (res) {
        var d = res.d || {};
        if (!res.r.ok || !d.ok) {
          return { ok: false, line: agent + ": " + (d.error || "calibration failed") + " — old list kept." };
        }
        if (!d.stored) return { ok: false, line: agent + ": " + (d.note || "nothing stored") };
        var parts = [];
        if (d.models && d.models.length) parts.push("models: " + d.models.join(", "));
        if (d.efforts && d.efforts.length) parts.push("efforts: " + d.efforts.join(", "));
        if (d.observed) parts.push("observed provider surface (evidence stored)");
        if (d.note) parts.push(d.note);
        return { ok: true, line: agent + " calibrated ✓ " + (parts.join(" · ") || "no switch surface") };
      })
      .catch(function (e) { return { ok: false, line: agent + ": " + (e.message || "request failed") }; });
  }

  function ctcCalibrate(agent) {
    if (!agent) return;
    ctcSetBusy(true);
    ctcResult("Calibrating " + agent + "… (opening a scratch pane / reading its catalog)");
    ctcRunOne(agent).then(function (res) {
      ctcResult(res.line, !res.ok);
      ctcLoad();          // repaint rows with fresh calibrated_at
      ctcSetBusy(false);
    });
  }

  //: the agent order currently on screen — captured ONCE, before the repaints start.
  function ctcAgentNames() {
    return Array.prototype.map.call(document.querySelectorAll("#ctc-tbody .ctc-btn"), function (b) {
      return b.getAttribute("data-agent");
    }).filter(Boolean);
  }

  // SEQUENTIAL on purpose: each probe spawns a scratch pane and drives a real TUI, and the server
  // takes one calibration at a time — firing them together would have several CLIs fighting for
  // terminals and most of them erroring. Every agent is awaited before the next starts, a failure
  // is logged and SKIPPED (never aborts the rest), and the row repaints as each one lands.
  async function ctcCalibrateAll() {
    var names = ctcAgentNames();
    if (!names.length) return;
    ctcSetBusy(true);
    ctcResult("");                       // clear the panel + reset the accumulated log
    ctcAppend("Calibrating " + names.length + " agents, one at a time — each finishes before the next starts.");
    var okCount = 0;
    var failed = [];
    for (var i = 0; i < names.length; i++) {
      var name = names[i];
      ctcAppend("(" + (i + 1) + "/" + names.length + ") " + name + "…");
      var res = await ctcRunOne(name);   // eslint-disable-line no-await-in-loop -- serial IS the feature
      ctcLog.pop();                      // drop the "…" placeholder — success stays silent, only
      if (res.ok) {                      // a failure earns a line: nothing new to know when it worked
        okCount++;
      } else {
        ctcAppend(res.line, true);
        failed.push(name);
      }
      ctcLoad();                         // fresh calibrated_at for the row that just finished
      ctcSetBusy(true);                  // ctcLoad re-rendered the buttons — keep them disabled
    }
    ctcAppend("— done: " + okCount + " ok, " + failed.length + " failed"
      + (failed.length ? " (" + failed.join(", ") + ")" : ""), failed.length > 0);
    ctcSetBusy(false);
  }

  function wireCrewTrainCalibration() {
    if (!el("ctc-tbody")) return;
    ctcWireMoreToggles();
    var all = el("ctc-all-btn");
    if (all) all.addEventListener("click", ctcCalibrateAll);
    ctcLoad();
  }

  // -------------------------------------------------------------- Collapsible sections
  // Each section header toggles its body; the open/closed state persists per browser. Default is
  // ALL COLLAPSED (the calm "scan then open" view) — a slug is only open once explicitly clicked.
  var SECTION_LS = "obs.settings.sections.v1";
  function readSectionState() {
    try { return JSON.parse(localStorage.getItem(SECTION_LS) || "{}") || {}; }
    catch (e) { return {}; }
  }
  function writeSectionState(state) {
    try { localStorage.setItem(SECTION_LS, JSON.stringify(state)); } catch (e) { /* private mode */ }
  }
  function wireSections() {
    var state = readSectionState();
    Array.prototype.forEach.call(document.querySelectorAll(".settings-section"), function (sec) {
      var slug = sec.getAttribute("data-section");
      var header = sec.querySelector(".section-header");
      var body = sec.querySelector(".section-body");
      if (!header || !body) return;
      function set(open) {
        sec.classList.toggle("open", open);
        header.setAttribute("aria-expanded", open ? "true" : "false");
        body.hidden = !open;
      }
      // Deep link: /settings#sec-<id> opens that section on load (and screenshots).
      var deepLinked = location.hash && body.id && location.hash.slice(1) === body.id;
      set(state[slug] === true || deepLinked);
      header.addEventListener("click", function () {
        var open = !sec.classList.contains("open");
        set(open);
        var s = readSectionState();
        s[slug] = open;
        writeSectionState(s);
      });
    });
  }

  // ---------------------------------------------------------------------------------------------
  // Screenshots in chat (Live Agent CLI): where the images are saved, what they take, how long sent
  // ones are kept, and Clear. Read-only readout from GET /api/attachments/summary; the retention
  // choice saves through the ordinary POST /api/settings; Clear is POST /api/attachments/clear_sent
  // behind an in-page confirm. No per-agent table lives here — the chat box says why at paste time.
  var shots = { data: null, busy: false };
  function shotsFmtBytes(n) {
    n = Number(n || 0);
    if (n >= 1073741824) return (n / 1073741824).toFixed(1) + " GB";
    if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
    if (n >= 1024) return Math.round(n / 1024) + " KB";
    return n ? n + " B" : "0 MB";
  }
  function shotsPlural(n, one, many) { return n + " " + (n === 1 ? one : many); }
  function shotsPathNote(d) {
    var v = "<code>OBSERVATORY_ATTACHMENTS_DIR</code>";
    if (d.path_from_env) {
      return "Set by " + v + ". Agents were tested reading from the default folder; a different one may make them ask permission.";
    }
    if (d.os === "darwin") return "The macOS default. To move it, set " + v + " and restart.";
    if (d.os === "windows") return "The Windows default (local, not the roaming profile). To move it, set " + v + " and restart.";
    return "The Linux default. To move it, set " + v + " and restart. Agents were tested reading from this folder; a different one may make them ask permission.";
  }
  function shotsSetKeep(days) {
    var r = el("shots-keep-" + days);
    if (r) r.checked = true;
  }
  function shotsPaint(d) {
    shots.data = d;
    el("shots").setAttribute("data-state", d.images ? "ready" : "empty");
    el("shots-error").hidden = true;
    el("shots-path").textContent = d.path;
    el("shots-path-note").innerHTML = shotsPathNote(d);
    el("shots-count").textContent = String(d.images);
    el("shots-size").textContent = shotsFmtBytes(d.bytes);
    el("shots-panes").textContent = String(d.terminals);
    el("shots-bar").style.width = (d.bytes ? Math.max(2, Math.round(100 * d.sent_bytes / d.bytes)) : 0) + "%";
    el("shots-split").textContent = d.images
      ? d.sent + " sent \u00b7 " + shotsPlural(d.unsent, "unsent draft", "unsent drafts")
        + " \u00b7 sizes count the pictures, their previews and their records \u00b7 cleanup runs when a new image arrives"
      : "No screenshots saved yet. They appear here after you paste one into a chat box.";
    shotsSetKeep(d.retention_days);
    var clear = el("shots-clear");
    clear.disabled = !d.sent || shots.busy;
    clear.title = d.sent ? "" : (d.images ? "Nothing to clear — every saved image is still waiting in a chat box" : "Nothing to clear — no images are saved");
    if (!d.sent) el("shots-confirm").hidden = true;
  }
  function shotsFail(msg) {
    el("shots").setAttribute("data-state", "error");
    var box = el("shots-error");
    box.hidden = false;
    box.textContent = "Could not read the screenshot store: " + msg + " ";
    var retry = document.createElement("button");
    retry.type = "button"; retry.className = "shots-btn"; retry.textContent = "Retry";
    retry.addEventListener("click", shotsLoad);
    box.appendChild(retry);
    el("shots-split").textContent = "Usage unavailable.";
    el("shots-clear").disabled = true;
  }
  async function shotsLoad() {
    el("shots").setAttribute("data-state", "loading");
    el("shots-split").textContent = "Loading\u2026";
    try {
      var r = await fetch("/api/attachments/summary", { cache: "no-store" });
      var d = await r.json().catch(function () { return {}; });
      if (!r.ok || !d.ok) throw new Error(d.error || "http " + r.status);
      shotsPaint(d);
    } catch (e) {
      shotsFail(e.message || "request failed");
    }
  }
  async function shotsSaveKeep(days) {
    var saved = el("shots-keep-saved");
    var group = document.querySelector(".shots-radios");
    saved.className = "shots-saved";
    saved.textContent = "Saving\u2026";
    group.setAttribute("aria-disabled", "true");
    try {
      var rr = await fetch("/api/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ attachments: { sent_retention_days: days } }),
      });
      var dd = await rr.json().catch(function () { return {}; });
      if (!rr.ok || !dd.ok) throw new Error(dd.error || "save failed");
      var stored = (((dd.settings || {}).attachments) || {}).sent_retention_days || days;
      shotsSetKeep(stored);
      if (shots.data) shots.data.retention_days = stored;
      saved.textContent = "Saved \u00b7 sent images are now kept " + stored + " days";
    } catch (e) {
      shotsSetKeep(shots.data ? shots.data.retention_days : 30);   // show what is really stored
      saved.className = "shots-saved bad";
      saved.textContent = "Not saved: " + (e.message || "save failed");
    } finally {
      group.removeAttribute("aria-disabled");
    }
  }
  async function shotsCopy() {
    var btn = el("shots-copy");
    var text = el("shots-path").textContent;
    function flash(label) { btn.textContent = label; setTimeout(function () { btn.textContent = "Copy"; }, 1400); }
    function select() {   // the clipboard was refused: leave the path selected so Ctrl+C works
      var range = document.createRange();
      range.selectNodeContents(el("shots-path"));
      var sel = window.getSelection();
      sel.removeAllRanges(); sel.addRange(range);
      flash("Selected");
    }
    try {
      await navigator.clipboard.writeText(text);
      flash("Copied");
    } catch (e) { select(); }
  }
  function shotsAskClear() {
    var d = shots.data;
    if (!d || !d.sent) return;
    el("shots-toast").textContent = "";
    el("shots-confirm-text").textContent = "Delete " + shotsPlural(d.sent, "sent image", "sent images")
      + " (" + shotsFmtBytes(d.sent_bytes) + ")? This can't be undone.";
    el("shots-confirm-yes").textContent = "Delete " + shotsPlural(d.sent, "image", "images");
    el("shots-confirm").hidden = false;
    el("shots-confirm-yes").focus();
  }
  async function shotsDoClear() {
    var toast = el("shots-toast");
    el("shots-confirm").hidden = true;
    shots.busy = true;
    el("shots-clear").disabled = true;
    toast.className = "shots-toast";
    toast.textContent = "Deleting\u2026";
    try {
      var r = await fetch("/api/attachments/clear_sent", { method: "POST" });
      var d = await r.json().catch(function () { return {}; });
      if (!r.ok || !d.ok) throw new Error(d.error || "http " + r.status);
      toast.textContent = "Deleted " + shotsPlural(d.deleted, "image", "images") + " \u00b7 " + shotsFmtBytes(d.bytes) + " freed";
      if (d.failed) {   // the folder refused some deletions (permissions): say so, never claim them gone
        toast.className = "shots-toast bad";
        toast.textContent += " \u00b7 " + shotsPlural(d.failed, "image", "images") + " could not be deleted (check the folder's permissions)";
      }
    } catch (e) {
      toast.className = "shots-toast bad";
      toast.textContent = "Not deleted: " + (e.message || "request failed");
    }
    shots.busy = false;
    var keep = toast.textContent, cls = toast.className;
    await shotsLoad();                     // the usage readout refreshes either way
    toast.className = cls; toast.textContent = keep;
  }
  function shotsInit() {
    if (!el("shots")) return;
    el("shots-copy").addEventListener("click", shotsCopy);
    el("shots-clear").addEventListener("click", shotsAskClear);
    el("shots-confirm-no").addEventListener("click", function () {
      el("shots-confirm").hidden = true; el("shots-clear").focus();
    });
    el("shots-confirm-yes").addEventListener("click", shotsDoClear);
    el("shots-confirm").addEventListener("keydown", function (e) {
      if (e.key === "Escape") { el("shots-confirm").hidden = true; el("shots-clear").focus(); }
    });
    Array.prototype.forEach.call(document.querySelectorAll('input[name="shots-keep"]'), function (r) {
      r.addEventListener("change", function () { shotsSaveKeep(Number(r.value)); });
    });
    shotsLoad();
  }

  document.addEventListener("DOMContentLoaded", function () {
    wireSections();   // collapse/expand + persist, independent of any field state
    wireTheme();   // independent of the timing fields below
    wireHoloVoice();     // HologramChat speech settings (shared with the Station) + engine install/start
    wireWavefront();     // Wavefront — Local Soldier: workspace picker + add/remove custom commands
    wireCrewTrainDefaults();   // Crew Train defaults — read-only role/agent tables
    wireCrewTrainCalibration();   // Crew Train — per-agent /model + /effort re-probe buttons
    // Loop Engine controls AUTO-SAVE on change (markers persist the instant you click them).
    var leEnabled = el("le-enabled");
    if (leEnabled) leEnabled.addEventListener("change", function () { updateLeState(); saveLoopEngine(); });
    var leAuto = el("le-auto");
    if (leAuto) leAuto.addEventListener("change", saveLoopEngine);
    var leAutoOwned = el("le-auto-owned");
    if (leAutoOwned) leAutoOwned.addEventListener("change", saveLoopEngine);
    var leDry = el("le-dry");
    if (leDry) leDry.addEventListener("change", function () { updateLeState(); saveLoopEngine(); });
    var leWord = el("le-word");
    if (leWord) leWord.addEventListener("change", saveLoopEngine);
    // Detection-rules editor: one delegated handler, so re-rendering the list keeps working.
    var leRules = el("le-rules");
    if (leRules) { leRules.addEventListener("click", onRuleAction); loadRules(); }
    loadCliBehaviour();   // read-only per-CLI send behaviour (no controls, so nothing to bind)
    shotsInit();          // Screenshots in chat: usage readout, keep-for choice, Clear
    // Holy Center lanes AUTO-SAVE on toggle (mirrors the Loop Engine controls).
    var hcP = el("hc-planning");
    if (hcP) hcP.addEventListener("change", function () { updateHcState(); saveHolyCenter(); });
    var hcS = el("hc-sending");
    if (hcS) hcS.addEventListener("change", function () { updateHcState(); saveHolyCenter(); });
    // "Start voice with the suite" AUTO-SAVES on toggle.
    var ssv = el("suite-start-voice");
    if (ssv) ssv.addEventListener("change", function () { paintStartVoice(!!ssv.checked); saveStartVoice(); });
    // Chat history transcript source: one delegated listener on the segmented pair.
    var chSrc = el("ch-source");
    if (chSrc) chSrc.addEventListener("click", function (ev) {
      var b = ev.target.closest(".seg");
      if (!b || !b.dataset.src) return;
      setChatSource(b.dataset.src);
      saveChatSource(b.dataset.src);
    });
    ["pg-max-live", "pg-scrollback", "pg-attach-margin", "pg-repaint-ms"].forEach(function (id) {
      var input = el(id);
      if (!input) return;
      input.addEventListener("input", schedulePaneGridSave);
      input.addEventListener("change", schedulePaneGridSave);
    });
    var detachedRender = el("pg-detached-render");
    if (detachedRender) detachedRender.addEventListener("change", schedulePaneGridSave);
    refreshPaneGridTileCount();
    var hours = el("all-aboard-hours");
    var finished = el("finished-seconds");
    var longIdle = el("long-idle-minutes");
    var thinking = el("thinking-seconds");
    if (!hours || !finished || !longIdle || !thinking) return;
    // Live readouts update as you type...
    hours.addEventListener("input", function () {
      var seconds = secondsFromHours(hours.value);
      el("all-aboard-seconds").textContent = fmtSeconds(seconds);
    });
    var turnHours = el("turn-timeout-hours");
    if (turnHours) {
      turnHours.addEventListener("input", function () {
        el("turn-timeout-seconds").textContent = fmtSeconds(secondsFromHours(turnHours.value));
      });
      turnHours.addEventListener("change", autoSaveTiming);
    }
    finished.addEventListener("input", function () {
      el("finished-readout").textContent = fmtDuration(finished.value);
    });
    longIdle.addEventListener("input", function () {
      el("long-idle-readout").textContent = fmtDuration(secondsFromMinutes(longIdle.value));
    });
    thinking.addEventListener("input", function () {
      el("thinking-readout").textContent = fmtDuration(thinking.value);
    });
    // ...and AUTO-SAVE on change (blur/Enter) — the mid-page Save/Crew/Status-defaults button row is
    // gone; crew timeout + the three timing fields now persist on commit like the toggles already do.
    // save() posts crew + terminal_status together (preserving the loop_engine block), same payload
    // the old Save button sent — pure trigger change, no behavior change.
    function autoSaveTiming() {
      save(secondsFromHours(hours.value), Number(finished.value),
        secondsFromMinutes(longIdle.value), Number(thinking.value));
    }
    hours.addEventListener("change", autoSaveTiming);
    finished.addEventListener("change", autoSaveTiming);
    longIdle.addEventListener("change", autoSaveTiming);
    thinking.addEventListener("change", autoSaveTiming);
    load();
  });
})();

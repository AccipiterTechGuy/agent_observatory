/* crew.js — Crew Deck command center: holo-bot roster, role assignment, custom briefings,
   Send-Pair, and a live pipeline diagram. Built on the shared app.css holo system. */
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

  var ROLE_TITLES = { PL: "Planner", RS: "Researcher", CO: "Coder", PO: "Polisher", TE: "Tester",
                      AU: "Auditor", SU: "Supervisor", DO: "Documenter", IN: "Integrator",
                      SY: "Synthesizer" };
  var ROLE_TOKENS = { PL: "planner", RS: "researcher", CO: "coder", PO: "polisher", TE: "tester",
                      AU: "auditor", SU: "supervisor", DO: "documenter", IN: "integrator",
                      SY: "synthesizer" };
  var CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳";
  var presets = {}, defaultPreset = "S5";
  var extraRS = 0;   // R2 (dynamic_roles): extra researcher slots beyond the template's 2
  var robots = [], selectedRobot = null, activeSlot = null;
  var lastTerms = [];   // full /api/terminals rows (every live pane, incl. busy crew members) — the
                        // status-card avatar lookup uses this so it resolves even for assigned agents.
  var assignments = {}, briefings = {}, briefEditing = null, briefFiles = null;
  var currentCrewId = null, pollTimer = null;
  var botTiles = {};   // pane_id -> {card, bot, kind, id, dot}

  function el(id) { return document.getElementById(id); }
  function esc(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;"); }
  function api(m, p, b) {
    return fetch(p, { method: m, headers: b ? { "Content-Type": "application/json" } : undefined,
      body: b ? JSON.stringify(b) : undefined }).then(function (r) { return r.json().catch(function () { return {}; }); });
  }

  // Stable per-pane panel number — delegate to the SHARED PaneNum (pane_num.js), the same
  // source the Terminal grid + Live list use, so a robot shows the IDENTICAL number on every
  // page. (This page used to keep its own copy that never reaped/compacted, so its numbers
  // drifted out of sync and left gaps like "5,1,2,3" — now it shares + reaps, see reapNums.)
  var NUM_KEY = (window.PaneNum && window.PaneNum.KEY) || "obs.pty.num";
  function numFor(sid) {
    if (window.PaneNum) return window.PaneNum.numFor(sid);
    var map; try { map = JSON.parse(localStorage.getItem(NUM_KEY) || "{}"); } catch (e) { map = {}; }
    if (map[sid] == null) {
      var used = {}; Object.keys(map).forEach(function (k) { used[map[k]] = 1; });
      var n = 1; while (used[n]) n++;
      map[sid] = n; try { localStorage.setItem(NUM_KEY, JSON.stringify(map)); } catch (e) {}
    }
    return map[sid];
  }
  // Free + compact numbers for panes that are no longer live, against the FULL terminal set
  // (not just free robots) so numbering matches the Terminal Page and never leaves stale gaps.
  function reapNums() {
    if (!window.PaneNum) return Promise.resolve();
    return api("GET", "/api/terminals", null).then(function (res) {
      var rows = (res && res.terminals) || [];   // /api/terminals -> {terminals:[...], generated_at}
      window.PaneNum.reap(rows.map(function (p) { return p.pane_id; }));
    }).catch(function () {});
  }

  // ---- holo bot helpers (server-owned visual_state + resolved media only) ----
  function makeBot() {
    var stage = document.createElement("div"); stage.className = "bot-stage m-idle";
    var img = document.createElement("img"); img.className = "bot-img"; img.alt = "bot";
    img.addEventListener("error", function () { img.style.opacity = ".3"; });
    stage.appendChild(img);
    return { stage: stage, img: img };
  }
  function updateBot(bot, row) {
    var st = (row && row.visual_state) || "idle";
    bot.stage.className = "bot-stage m-" + st;
    var src = row && row.media && row.media.photo_url;
    if (!src) { bot.img.removeAttribute("src"); bot.img.style.opacity = ".3"; return; }
    bot.img.style.opacity = "";
    if (bot.img.getAttribute("src") !== src) bot.img.src = src;
  }
  function stillBot(row) {
    var st = esc((row && row.visual_state) || "idle");   // escaped once: it lands in a class attribute
    var src = row && row.media && row.media.photo_url;
    return '<div class="bot-stage m-' + st + '">' + (src
      ? '<img class="bot-img" src="' + esc(src) + '" onerror="this.style.opacity=.3">'
      : '<span class="hint">no media</span>') + '</div>';
  }

  // ---- ANIMATED status avatar (identical to the Current Live Sessions tr-avatar: plays the .webm
  // clip for the agent's visual_state, photo as poster). Ported verbatim so the crew status cards
  // match the live-sessions side exactly (thinking / working / idle / waiting all animate). ----
  function motionReduced() {
    try { return window.matchMedia("(prefers-reduced-motion: reduce)").matches; } catch (e) { return false; }
  }
  function showPhoto(video, img) {
    try { video.pause(); } catch (e) {}
    video.style.display = "none"; img.style.display = "block";
  }
  function loadResolvedMedia(video, img, media) {
    media = media || {};
    var photo = media.photo_url || "", clip = media.video_url || "";
    img.src = photo; img.style.display = "block";
    video.poster = photo; showPhoto(video, img); video.removeAttribute("src");
    if (!clip || motionReduced()) return;
    video.src = clip; video.style.display = "block";
    video.addEventListener("canplay", function promote() {
      video.removeEventListener("canplay", promote);
      var played; try { played = video.play(); } catch (e) { return showPhoto(video, img); }
      Promise.resolve(played).then(function () {
        if (video.getAttribute("src") === clip) img.style.display = "none";
      }).catch(function () { showPhoto(video, img); });
    });
    try { video.load(); } catch (e) { showPhoto(video, img); }
  }
  function makeStatusAv() {
    var avatar = document.createElement("div"); avatar.className = "tr-avatar";
    var vid = document.createElement("video"); vid.className = "av-video";
    vid.muted = true; vid.autoplay = true; vid.loop = true; vid.playsInline = true; vid.preload = "auto";
    vid.setAttribute("muted", ""); vid.setAttribute("playsinline", ""); vid.setAttribute("autoplay", ""); vid.setAttribute("loop", "");
    var img = document.createElement("img"); img.className = "av-img"; img.alt = "agent";
    vid.addEventListener("error", function () { showPhoto(vid, img); });
    avatar.appendChild(img); avatar.appendChild(vid);
    return { avatar: avatar, vid: vid, img: img, lastClip: undefined };
  }
  function updateStatusAv(av, row) {
    var media = (row && row.media) || {};
    var vs = (row && row.visual_state) || "idle";
    av.avatar.className = "tr-avatar" + (!media.video_url ? " m-" + vs : "");
    var key = [row && row.media_target_id, row && row.media_set_id, vs, media.asset_revision].join("|");
    if (key !== av.lastClip) { av.lastClip = key; loadResolvedMedia(av.vid, av.img, media); }
  }

  // ---- assignment helpers ----
  function disambig(order) {
    var counts = {}; order.forEach(function (c) { counts[c] = (counts[c] || 0) + 1; });
    var seen = {}, out = [];
    order.forEach(function (c) {
      if (counts[c] > 1) { seen[c] = (seen[c] || 0) + 1; out.push(c + "#" + seen[c]); } else out.push(c);
    });
    return out;
  }
  function roleTok(code) {
    var base = code.split("#")[0];
    return code.indexOf("#") >= 0 ? code.toLowerCase() : (ROLE_TOKENS[base] || base.toLowerCase());
  }
  function roleTitle(code) { return ROLE_TITLES[code.split("#")[0]] || code; }
  function presetOrder() {
    var p = presets[el("preset").value];
    if (!p) return [];
    var base = disambig(p.order);
    if (!p.dynamic_roles || !extraRS) return base;
    // R2: N is implied by the slots the operator claims — extend the researcher run
    var rs = base.filter(function (c) { return c.indexOf("RS#") === 0; }).length;
    var out = [];
    for (var i = 1; i <= rs + extraRS; i++) out.push("RS#" + i);
    base.forEach(function (c) { if (c.indexOf("RS#") !== 0) out.push(c); });
    return out;
  }
  function slotGlyph(code) {
    if (code.split("#")[0] === "SY") return "S";
    var n = parseInt(code.split("#")[1] || "1", 10);
    return (n >= 1 && n <= CIRCLED.length) ? CIRCLED.charAt(n - 1) : "#" + n;
  }
  function synthSlot(order, code) {
    // who performs the synthesis: the dedicated SY if present, else the LAST researcher doubles
    // (agent ② of the R8 pair) — same rule as crew/roles.py _research_synth_code
    var hasSY = order.some(function (c) { return c.split("#")[0] === "SY"; });
    if (hasSY) return code.split("#")[0] === "SY";
    var rs = order.filter(function (c) { return c.split("#")[0] === "RS"; });
    return rs.length > 0 && code === rs[rs.length - 1];
  }
  function roleOf(paneId) { return Object.keys(assignments).filter(function (k) { return assignments[k] === paneId; })[0]; }
  // The roster card's state pill, matching the reference crew_view.js: PROCESSING reads WORKING,
  // a real ASKING reads ASKING (the pane is parked on a prompt and needs the operator), and every
  // other backend state — WAITING ("tail changed recently"), THINKING, IDLE — reads IDLE. WAITING
  // must never be shown as ASKING: a shell that is merely printing is not asking for anything.
  function stateLabel(s) {
    var u = String(s || "IDLE").toUpperCase();
    if (u === "PROCESSING") return "WORKING";
    if (u === "ASKING") return "ASKING";
    return "IDLE";
  }
  window.__crewStateLabel = stateLabel;   // exposed for the browser mapping test

  function assign(code, pane) {
    Object.keys(assignments).forEach(function (k) { if (assignments[k] === pane) delete assignments[k]; });
    assignments[code] = pane; selectedRobot = null; activeSlot = null;
    renderSlots(); renderRoster();
  }
  function unassign(code) { delete assignments[code]; delete briefings[code]; activeSlot = null; renderSlots(); renderRoster(); }

  // ---- roster (animated, reconciled to avoid video flicker) ----
  function renderRoster() {
    var box = el("roster");
    el("roster-count").textContent = robots.length ? robots.length + (robots.length === 1 ? " unit" : " units") : "";
    Array.prototype.slice.call(box.children).forEach(function (c) { if (!c.classList || !c.classList.contains("crew-bot")) c.remove(); });
    if (!robots.length && !Object.keys(botTiles).length) { box.innerHTML = '<div class="hint">no free robots — open some on the Terminal Page.</div>'; return; }
    var seen = {};
    robots.forEach(function (r) {
      seen[r.pane_id] = 1;
      var t = botTiles[r.pane_id];
      if (!t) {
        var card = document.createElement("div"); card.className = "crew-bot";
        card.setAttribute("data-agent", r.agent_kind || r.command || "");
        // top HUD: stable panel number + state pill (IDLE / WORKING / ASKING)
        var hudTop = document.createElement("div"); hudTop.className = "cb-hud-top";
        var num = document.createElement("div"); num.className = "cb-num"; hudTop.appendChild(num);
        var pill = document.createElement("div"); pill.className = "cb-state-pill IDLE";
        pill.innerHTML = '<span class="dot"></span><span class="st"></span>';
        hudTop.appendChild(pill);
        card.appendChild(hudTop);
        var bot = makeBot(); card.appendChild(bot.stage);
        // bottom HUD: agent kind + the pane/session id (hex) the agents report
        var hudBottom = document.createElement("div"); hudBottom.className = "cb-hud-bottom";
        var kind = document.createElement("div"); kind.className = "cb-kind"; hudBottom.appendChild(kind);
        var idb = document.createElement("div"); idb.className = "cb-id"; hudBottom.appendChild(idb);
        card.appendChild(hudBottom);
        t = { card: card, bot: bot, kind: kind, num: num, dot: pill, st: pill.querySelector(".st"), id: idb };
        botTiles[r.pane_id] = t; box.appendChild(card);
      }
      updateBot(t.bot, r);
      t.num.textContent = "#" + numFor(r.pane_id);   // the card/reference read "#N", not "N"
      t.id.textContent = r.pane_id;          // the session/pane id (hex) — same handle the agents report
      t.id.title = "pane id " + r.pane_id;
      t.kind.textContent = (r.agent_kind || r.command || "shell") + (r.is_ai ? "" : " · shell");
      t.card.setAttribute("data-agent", r.agent_kind || r.command || "");
      var label = stateLabel(r.state || "IDLE");
      t.dot.className = "cb-state-pill " + label;
      t.st.textContent = label;
      var role = roleOf(r.pane_id);
      var badge = t.card.querySelector(".cb-role");
      if (role) { if (!badge) { badge = document.createElement("div"); badge.className = "cb-role"; t.card.appendChild(badge); } badge.textContent = role; }
      else if (badge) badge.remove();
      t.card.className = "crew-bot" + (r.pane_id === selectedRobot ? " sel" : "") +
        (role ? " assigned" : "") + (r.claimed ? " claimed" : "");
      t.card.onclick = r.claimed ? null : (function (pid) {
        return function () {
          var mine = roleOf(pid);
          if (mine && !selectedRobot && !activeSlot) { unassign(mine); return; }
          selectedRobot = (selectedRobot === pid) ? null : pid;
          if (selectedRobot && activeSlot) assign(activeSlot, selectedRobot); else renderRoster();
        };
      })(r.pane_id);
    });
    Object.keys(botTiles).forEach(function (pid) {
      if (!seen[pid]) { var t = botTiles[pid]; if (t.card.parentNode) t.card.parentNode.removeChild(t.card); delete botTiles[pid]; }
    });
    updatePairButton();
  }

  // ---- presets + slots ----
  function renderPresetOptions() {
    var sel = el("preset"); sel.innerHTML = "";
    Object.keys(presets).forEach(function (code) {
      var p = presets[code];
      var o = document.createElement("option"); o.value = code;
      o.textContent = code + " — " + p.label + " (" + p.order.length + " agents · engine " + p.engine + ")";
      sel.appendChild(o);
    });
    sel.value = defaultPreset in presets ? defaultPreset : Object.keys(presets)[0];
    sel.onchange = onPresetChange; onPresetChange();
  }
  function hasResearcher(p) { return ((p && p.order) || []).indexOf("RS") >= 0; }
  // Prompt Boxes header badges follow the Scenario Preset: the deck trigger's quick badge, the
  // drawer's active chip, and the Focused scope button all name the newly selected preset.
  function updatePromptHeader(p) {
    var code = el("preset").value;
    var order = presetOrder();
    var badge = el("pt-quick-badge");
    if (badge) badge.textContent = code + " · " + order.length + " roles";
    var chip = el("cpb-active-chip");
    if (chip) chip.textContent = "Active preset: " + code + " — " + (p.label || "");
    var scopeBtn = el("scope-btn-active");
    if (scopeBtn) scopeBtn.textContent = "Focused: " + code + " (Active)";
  }
  function onPresetChange() {
    var p = presets[el("preset").value];
    assignments = {}; briefings = {}; activeSlot = null; extraRS = 0; el("brief-pop-host").innerHTML = "";
    var research = p.topology === "research";
    // research presets mint a Research_main/ session dir — no worktree, no arena box
    var rowRepo = el("row-repo"), rowBox = el("row-box");
    if (rowRepo) rowRepo.style.display = research ? "none" : "";
    if (rowBox) rowBox.style.display = research ? "none" : "";
    var arenaBtn = el("btn-toggle-arena");   // no arena on a research preset, so no button to open it
    if (arenaBtn) arenaBtn.style.display = research ? "none" : "";
    // research mode (which RS prompt box the crew is served) — only a preset WITH a researcher
    var rowMode = el("row-research-mode");
    if (rowMode) rowMode.style.display = hasResearcher(p) ? "" : "none";
    el("preset-desc").textContent = "engine " + p.engine + " · " + p.topology + " · " +
      disambig(p.order).join(" → ") +
      (research ? "  (parallel research → synthesis · researchers need different families)" : "");
    renderSlots(); renderRoster();
    updatePromptHeader(p);
    // STRICT scenario-switch sync: the drawer snaps to Focused on the new preset and opens only
    // its row (crew_prompt_boxes.js marks .active-preset-row on it and closes the rest).
    if (window.__crewPromptBoxes) window.__crewPromptBoxes.setScope(el("preset").value);
  }
  function renderSlots() {
    var box = el("slots"); box.innerHTML = "";
    var p = presets[el("preset").value] || {};
    var research = p.topology === "research";
    var order = presetOrder();
    order.forEach(function (code, idx) {
      if (idx > 0) {
        var arr = document.createElement("span");
        arr.className = "slot-arrow";
        arr.textContent = "→";
        box.appendChild(arr);
      }
      var pane = assignments[code];
      var rob = robots.filter(function (r) { return r.pane_id === pane; })[0];
      var custom = briefings[code] && briefings[code].mode && briefings[code].mode !== "default";
      var s = document.createElement("div");
      s.className = "slot" + (pane ? " filled" : "") + (activeSlot === code ? " active" : "") + (custom ? " custom" : "");
      s.setAttribute("data-role", code.split("#")[0]);   // role-signature chip colour per slot
      var inner = "<b>" + (research ? slotGlyph(code) + " " : "") + esc(code) + "</b> " + esc(roleTitle(code)) +
        (research && synthSlot(order, code) && code.split("#")[0] !== "SY"
          ? ' <span class="badge-synth">+SYNTH</span>' : "") +
        (rob ? " · " + esc(rob.agent_kind || "bot") + " #" + esc(String(pane).slice(0, 6)) : "");
      if (pane) inner += ' <span class="slot-edit" title="custom brief">✎</span> <span class="slot-x" title="remove">✕</span>';
      s.innerHTML = inner;
      s.onclick = function (ev) {
        if (ev.target.classList.contains("slot-x")) { unassign(code); return; }
        if (ev.target.classList.contains("slot-edit")) { openBrief(code); return; }
        if (selectedRobot) assign(code, selectedRobot);
        else if (assignments[code]) unassign(code);
        else { activeSlot = (activeSlot === code ? null : code); renderSlots(); }
      };
      box.appendChild(s);
    });
    if (p.dynamic_roles) {
      // R2: N implied by claimed slots — add/remove researcher slots (min = the template's 2)
      var add = document.createElement("div");
      add.className = "slot slot-add";
      add.textContent = "+ researcher";
      add.title = "add a researcher slot (N = however many you claim)";
      add.onclick = function () { extraRS += 1; renderSlots(); updatePromptHeader(p); };
      box.appendChild(add);
      if (extraRS > 0) {
        var rm = document.createElement("div");
        rm.className = "slot slot-add";
        rm.textContent = "− researcher";
        rm.title = "remove the last researcher slot";
        rm.onclick = function () {
          var rsCount = order.filter(function (c) { return c.indexOf("RS#") === 0; }).length;
          var last = "RS#" + rsCount;
          delete assignments[last]; delete briefings[last];
          extraRS -= 1; renderSlots(); updatePromptHeader(p);
        };
        box.appendChild(rm);
      }
    }
    updatePairButton();
  }
  function updatePairButton() {
    var order = presetOrder();
    var ready = order.length >= 2 && order.every(function (c) { return assignments[c]; }) && el("goal").value.trim();
    el("send-pair").disabled = !ready;
  }

  // ---- custom briefing popover ----
  function ensureBriefFiles(cb) {
    if (briefFiles) { cb(); return; }
    api("GET", "/api/crew/briefing-files", null).then(function (r) { briefFiles = r.files || []; cb(); });
  }
  function openBrief(code) {
    briefEditing = code;
    ensureBriefFiles(function () {
      var cur = briefings[code] || { mode: "default" };
      var host = el("brief-pop-host");
      var fileOpts = (briefFiles || []).map(function (f) {
        return '<option value="' + esc(f.path) + '"' + (cur.file === f.path ? " selected" : "") + ">" + esc(f.name) + "</option>";
      }).join("") || '<option value="">(no .md files in the briefing library)</option>';
      host.innerHTML =
        '<div class="brief-pop"><div><b>' + esc(code) + " — " + esc(roleTitle(code)) + '</b> custom brief ' +
        '<span class="hint">(default = built-in role brief; contract clauses are always added)</span></div>' +
        '<div class="seg" role="group">' +
          '<button class="seg seg-btn" data-m="default">Default</button>' +
          '<button class="seg seg-btn" data-m="paste">Paste MD</button>' +
          '<button class="seg seg-btn" data-m="file">From file</button></div>' +
        '<div id="brief-body"></div>' +
        '<div style="margin-top:8px"><button class="btn" id="brief-save">Save</button> ' +
        '<button class="btn" id="brief-cancel">Close</button></div>' +
        '<textarea id="brief-paste" style="display:none">' + esc(cur.text || "") + '</textarea>' +
        '<select id="brief-file" style="display:none">' + fileOpts + '</select></div>';
      function setMode(m) {
        Array.prototype.slice.call(host.querySelectorAll(".seg-btn")).forEach(function (b) { b.classList.toggle("on", b.getAttribute("data-m") === m); });
        var body = el("brief-body");
        if (m === "paste") { el("brief-paste").style.display = ""; el("brief-file").style.display = "none"; body.innerHTML = ""; body.appendChild(el("brief-paste")); }
        else if (m === "file") { el("brief-file").style.display = ""; el("brief-paste").style.display = "none"; body.innerHTML = ""; body.appendChild(el("brief-file")); }
        else { el("brief-paste").style.display = "none"; el("brief-file").style.display = "none"; body.innerHTML = '<div class="hint">Uses the built-in ' + esc(roleTitle(code)) + " briefing.</div>"; }
        host._mode = m;
      }
      Array.prototype.slice.call(host.querySelectorAll(".seg-btn")).forEach(function (b) { b.onclick = function () { setMode(b.getAttribute("data-m")); }; });
      el("brief-save").onclick = function () {
        var m = host._mode || "default";
        if (m === "paste") briefings[code] = { mode: "paste", text: el("brief-paste").value };
        else if (m === "file") briefings[code] = { mode: "file", file: el("brief-file").value };
        else delete briefings[code];
        host.innerHTML = ""; renderSlots();
      };
      el("brief-cancel").onclick = function () { host.innerHTML = ""; };
      setMode(cur.mode || "default");
    });
  }

  // ---- send pair ----
  function sendPair() {
    var p = presets[el("preset").value];
    var body = { preset: p.code, goal: el("goal").value.trim(), assignments: assignments,
                 engine: p.engine, briefings: briefings };
    var repo = el("repo").value.trim(); if (repo) body.target_repo = repo;
    // which RS box this crew gets — only meaningful for a preset that HAS a researcher; the
    // server records it on the crew (auto|repo|fresh) and defaults it to auto when absent.
    var mode = el("research-mode");
    if (mode && hasResearcher(p)) body.research_mode = mode.value;
    // 🪤 LOCAL-ONLY trap pointer: rides the same POST; the server VALIDATES it (must resolve
    // under the arena) and uses it ONLY for sandbox:True (local) soldiers — inert for claude/codex.
    // only what the operator can see is sent: a collapsed arena row (or a research preset's hidden one)
    // keeps its text for when it is reopened, but a path nobody can see must not ride along.
    var box = el("box").value.trim(); if (box && el("row-box").offsetParent !== null) body.box = box;
    el("send-pair").disabled = true; el("create-msg").textContent = "creating crew…";
    api("POST", "/api/crew", body).then(function (res) {
      if (!res.ok) { el("create-msg").textContent = "error: " + (res.error || "create failed"); updatePairButton(); return; }
      currentCrewId = res.crew_id;
      el("create-msg").textContent = "crew " + res.crew_id + " · ws " + res.workspace + (res.worktree ? " (worktree " + res.branch + ")" : "");
      return api("POST", "/api/crew/" + currentCrewId + "/send_pair", null);
    }).then(function (sp) { if (sp) startPolling(); });
  }

  // ---- crew status + pipeline + EMBEDDED live terminals ----
  var enc = new TextEncoder();
  var crewCards = {};   // crew_id -> {card, statusEl, termsEl}
  var crewTerms = {};   // pane_id -> {tile, term, fit, ws}

  function startPolling() { if (pollTimer) pollTimer.stop(); pollTimer = awaitedEvery(pollStatus, 2500, true); }
  // live pane-id set (from /api/terminals), refreshed each poll — used to tell whether a FINISHED
  // crew's agents are still alive (so it lingers with a "Close agents" button until cleaned up).
  var livePanesNow = {};
  function crewLiveAgents(c) {
    return (c.order || []).reduce(function (n, code) {
      var m = (c.roles || {})[code] || {};
      return n + ((m.pane_id && livePanesNow[m.pane_id]) ? 1 : 0);
    }, 0);
  }
  function pollStatus() {
    return Promise.all([api("GET", "/api/crew", null), api("GET", "/api/terminals", null)]).then(function (r) {
      var list = r[0] || {};
      var terms = (r[1] && r[1].terminals) || [];   // /api/terminals -> {terminals:[...], generated_at}
      lastTerms = terms;   // every live pane (with visual_state + media) for the status-card lookup
      var crews = (list.crews || []);
      livePanesNow = {};
      terms.forEach(function (p) { if (p && p.pane_id) livePanesNow[p.pane_id] = 1; });
      var ACTIVE = ["forming", "all_aboard", "running"];
      crews.sort(function (a, b) { return (b.crew_id || "").localeCompare(a.crew_id || ""); });
      // Show ACTIVE crews (the live command center) PLUS any NON-active crew whose agents are still
      // alive — done, aborted, OR blocked. Each lingers as its OWN card with its OWN "Close agents"
      // button, so you can read THAT crew's panels and close it on your terms (every crew has its own
      // button — never one shared close that leaves the others' agents running). Auto-close is NOT
      // done; once a crew's agents are gone its card drops on the next poll. History -> Closed Sessions.
      var shown = crews.filter(function (c) {
        return ACTIVE.indexOf(c.status) >= 0 || crewLiveAgents(c) > 0;
      });
      var details = {};
      var detailsDone = Promise.all(shown.map(function (c) {
        return api("GET", "/api/crew/" + encodeURIComponent(c.crew_id), null).then(function (d) { if (d.ok) details[c.crew_id] = d; });
      })).then(function () { renderCrews(shown, details); });
      var roster = loadRoster();
      return Promise.all([detailsDone, roster]);   // the awaited poll timer waits for all of it
    });
  }

  // reconcile crew cards (so embedded xterm terminals persist across polls — no flicker/WS churn)
  function renderCrews(shown, details) {
    var host = el("crews");
    var stub = host.querySelector(".hint"); if (stub) stub.remove();
    if (!shown.length && !Object.keys(crewCards).length) {
      host.innerHTML = '<div class="hint">no crew yet — build one above.</div>'; return;
    }
    var seen = {}, neededPanes = {};
    shown.forEach(function (st) {
      seen[st.crew_id] = 1;
      var c = crewCards[st.crew_id];
      if (!c) {
        var card = document.createElement("div"); card.className = "crew-card"; card.setAttribute("data-crew", st.crew_id);
        var statusEl = document.createElement("div"); statusEl.className = "cc-status"; card.appendChild(statusEl);
        var termsEl = document.createElement("div"); termsEl.className = "cc-terms"; card.appendChild(termsEl);
        c = { card: card, statusEl: statusEl, termsEl: termsEl }; crewCards[st.crew_id] = c; host.appendChild(card);
      }
      c.card.className = "crew-card" + (["done", "aborted"].indexOf(st.status) >= 0 ? " finished" : "");
      c.statusEl.innerHTML = crewStatusHTML(st, details[st.crew_id]);
      if (details[st.crew_id]) {   // embed a live terminal per member for ACTIVE crews
        st.order.forEach(function (code) {
          var m = (st.roles || {})[code] || {}; if (!m.pane_id) return;
          neededPanes[m.pane_id] = 1;
          ensureTerm(c.termsEl, code, m.pane_id);
        });
      }
    });
    Object.keys(crewCards).forEach(function (id) {
      if (!seen[id]) { var cc = crewCards[id]; if (cc.card.parentNode) cc.card.parentNode.removeChild(cc.card); delete crewCards[id]; }
    });
    Object.keys(crewTerms).forEach(function (pid) {
      if (!neededPanes[pid]) {
        var t = crewTerms[pid];
        try { if (t.ws) t.ws.close(); } catch (e) {}
        try { t.term.dispose(); } catch (e) {}
        if (t.tile.parentNode) t.tile.parentNode.removeChild(t.tile);
        delete crewTerms[pid];
      }
    });
  }

  // Every field below comes from a crew's crew.md frontmatter (status, crew_id, preset, engine,
  // order, current_turn) or its log — text any agent in the crew can write. It is escaped for the
  // HTML it lands in, a class name keeps only [\w-], and the action buttons carry the crew id as
  // DATA (data-crew-id), dispatched by one delegated listener — never spliced into inline JS
  // (security audit 2026-11-14, item 3: `onclick="window.__crewClose('<crew_id>')"` ran any
  // crew_id containing a quote as script).
  function crewStatusHTML(st, detail) {
    var sb = "sb-" + String(st.status).replace("all_aboard", "running").replace(/[^\w-]/g, "");
    var aboard = (detail && detail.aboard) || {};
    var verdicts = verdictsFromLog(detail && detail.log_tail);
    var nodes = st.order.map(function (code, i) {
      var tok = roleTok(code);
      var m = (st.roles || {})[code] || {};
      var robot = robots.find(function (r) { return r.pane_id === m.pane_id; });
      var isTurn = st.current_turn === code;
      var joined = aboard[tok];
      var v = verdicts[tok];
      var arrow = i > 0 ? '<div class="parrow">▶</div>' : "";
      // LAZY SPAWN: a role with no pane has not reached its turn yet. It is not missing or
      // broken — it is waiting to be born, so it shows dimmed with no agent number.
      var pending = !m.pane_id;
      // panel number (same stable #N as the roster / Terminal page) so each floating agent is
      // identifiable at a glance, next to its role code.
      var numHtml = m.pane_id ? ' <span class="pn-num">#' + numFor(m.pane_id) + "</span>" : "";
      var title = pending ? code + " · pane opens when its turn comes"
                          : code + " · " + (m.pane_id || "");
      return arrow + '<div class="pnode' + (isTurn ? " turn" : "") + (pending ? " pending" : "") +
        '" title="' + esc(title) + '">' + stillBot(robot) +
        '<div class="pn-label">' + esc(code) + numHtml +
        (pending ? " ·" : (joined === false ? " …" : (joined ? " ✓" : ""))) + "</div>" +
        (v ? '<span class="chip v-' + esc(v) + '">' + esc(v) + "</span>" : "") + "</div>";
    }).join("");
    var needsFix = Object.keys(verdicts).some(function (k) { return verdicts[k] === "NEEDS_FIX" || verdicts[k] === "FAIL" || verdicts[k] === "REJECT"; });
    var rework = (needsFix && st.status === "running") ? '<div class="rework">↳ rework: NEEDS_FIX/FAIL/REJECT loops back to the coder</div>' : "";
    var missing = (detail && detail.missing && detail.missing.length) ? '<div class="hint" style="color:var(--bad)">missing: ' + detail.missing.map(esc).join(", ") + "</div>" : "";
    var tail = activityHTML(detail);   // Transcript (default) | Raw — sticky toggle, parsed client-side
    // active crew -> Abort; any NON-active crew (done/aborted/blocked) with live agents -> its OWN
    // Close-agents button (kills only THAT crew's lingering panes; close_panes refuses only RUNNING).
    var isFinished = ["forming", "all_aboard", "running"].indexOf(st.status) < 0;
    var nLive = crewLiveAgents(st);
    // A BLOCKED crew can be RESUMED (re-driven from where it stopped) as long as its agents are
    // still alive — re-prompt a paused agent / clear a BLOCKER, then click Resume to continue.
    var idAttr = ' data-crew-id="' + esc(st.crew_id) + '"';
    var resumeBtn = (st.status === "blocked" && nLive > 0)
      ? ' <button class="btn btn-resume" data-crew-act="resume"' + idAttr + '>Resume</button>'
      : "";
    var abort = isFinished
      ? resumeBtn + ' <button class="btn btn-close" data-crew-act="close"' + idAttr + '>Close agents' + (nLive ? " (" + nLive + ")" : "") + "</button>"
      : ' <button class="btn" data-crew-act="abort"' + idAttr + '>Abort</button>';
    // the pipeline lives INSIDE the head row (after Abort, pushed right via margin-left:auto) so the
    // agents fill the empty space beside the button instead of floating over the log below.
    var badgeText = st.status.toUpperCase() +
      ((["forming", "all_aboard", "running"].indexOf(st.status) >= 0 && st.current_turn
        ? " · TURN: " + st.current_turn : ""));

    return '<div class="cc-head"><span class="statusbadge ' + sb + '">' + esc(badgeText) + "</span>" +
      '<span class="hint">' + esc(st.preset) + " · engine " + esc(st.engine) + " · " + esc(st.crew_id) + " · " + esc(st.goal || "") + "</span>" + abort +
      '<div class="pipeline">' + nodes + "</div></div>" + rework + missing + tail;
  }

  // STATUS-IMAGE card per crew agent (NOT a live xterm). The old per-agent embed was a full xterm.js
  // emulator + its OWN WebSocket streaming a flooding PTY — the single heaviest thing on the crew page
  // when a crew is producing output. The activity you actually need here is the agent's STATE, which
  // the server-owned visual_state hologram + badge convey for free; read the raw stream on the
  // Terminal Page if needed. Refreshed each poll (cheap: an <img> + a word, no stream).
  function ensureTerm(host, code, paneId) {
    var t = crewTerms[paneId];
    if (!t) {
      var tile = document.createElement("div"); tile.className = "cterm cstat";
      tile.innerHTML = '<div class="cterm-hd"><b>' + esc(roleTitle(code)) + "</b>" +
        ' <span class="num">#' + numFor(paneId) + '</span>' +
        ' <span class="sid" title="ptyd session id — close with: crewctl close &lt;crew_id&gt;">' + esc(paneId) + '</span>' +
        '<span class="pane-state"><span class="dot"></span></span></div>';
      var av = makeStatusAv(); tile.appendChild(av.avatar);
      var lbl = document.createElement("div"); lbl.className = "cstat-label"; tile.appendChild(lbl);
      host.appendChild(tile);
      t = { tile: tile, av: av, lbl: lbl }; crewTerms[paneId] = t;
    } else if (t.tile.parentNode !== host) {
      host.appendChild(t.tile);
    }
    var row = lastTerms.find(function (r) { return r.pane_id === paneId; })
           || robots.find(function (r) { return r.pane_id === paneId; });
    updateStatusAv(t.av, row);
    var st = (row && row.visual_state) || "idle";
    if (t.lbl) t.lbl.textContent = st;
    var ps = t.tile.querySelector(".pane-state");
    if (ps) ps.className = "pane-state " + ({ working: "PROCESSING", thinking: "THINKING", waiting: "ASKING", finished: "PROCESSING" }[st] || "IDLE");
  }
  function verdictsFromLog(tail) {
    var v = {};
    (tail || []).forEach(function (l) {
      var m = l.match(/\(([^)]+)\):\s*DECISION:\s*(PASS|NEEDS_FIX|FAIL|REJECT)/);
      if (m) v[m[1].trim()] = m[2];
      var b = l.match(/\(([^)]+)\):\s*BLOCKER:/);
      if (b) v[b[1].trim()] = "BLOCKER";
    });
    return v;
  }
  window.__crewAbort = function (id) { id = encodeURIComponent(id); api("POST", "/api/crew/" + id + "/abort", null).then(pollStatus); };
  // Resume a BLOCKED crew: re-drive the engine from where it stopped (current_turn) so you can
  // continue after re-prompting a paused agent / clearing a BLOCKER — without re-running done turns.
  window.__crewResume = function (id) {
    id = encodeURIComponent(id);
    api("POST", "/api/crew/" + id + "/resume", null).then(function (r) {
      if (r && r.ok === false) alert("resume failed: " + (r.error || "?"));
      pollStatus();
    });
  };
  // Close a FINISHED crew's lingering agent panes (kills them). On success the agents go away and the
  // card drops on the next poll. Only offered for done/aborted crews — never auto-fired.
  window.__crewClose = function (id) {
    id = encodeURIComponent(id);
    api("POST", "/api/crew/" + id + "/close", null).then(function (r) {
      if (r && r.ok === false) alert("close failed: " + (r.error || "?"));
      pollStatus();
    });
  };

  // ---- activity: Transcript (default) | Raw ----------------------------------
  // The log.md feed is already structured ([ts] name (role): text); Transcript renders it as a
  // chat-style thread, Raw keeps the append-only dump. Mode is sticky (localStorage) so it survives
  // the 2.5s re-render. Parsing is client-side (no backend change) so it works while a crew runs.
  var LOGMODE_KEY = "obs.crew.logmode";
  function logMode() { try { return localStorage.getItem(LOGMODE_KEY) || "transcript"; } catch (e) { return "transcript"; } }
  function setLogMode(m) { try { localStorage.setItem(LOGMODE_KEY, m); } catch (e) {} }
  var ROLE_COL = { planner: "#7aa2f7", coder: "#9ece6a", polisher: "#e0af68", tester: "#bb9af7",
                   auditor: "#f7768e", supervisor: "#2ac3de", researcher: "#73daca", system: "#7f8aa8" };
  function cap(s) { return s ? s.charAt(0).toUpperCase() + s.slice(1) : s; }
  function relTime(ts) {
    var t = Date.parse(ts); if (isNaN(t)) return "";
    var s = (Date.now() - t) / 1000;
    if (s < 60) return Math.max(0, Math.round(s)) + "s";
    if (s < 3600) return Math.round(s / 60) + "m";
    return Math.round(s / 3600) + "h";
  }
  // Raw lines -> [{ts,name,role,text}]; '#' header lines dropped, continuation lines folded up.
  function parseLog(tail) {
    var out = [], cur = null;
    (tail || []).forEach(function (ln) {
      if (/^\s*#/.test(ln)) return;
      var m = ln.match(/^\[([^\]]+)\]\s*(.*?)\s*\(([^)]+)\):\s*([\s\S]*)$/);
      if (m) { cur = { ts: m[1], name: m[2].trim(), role: m[3].trim().toLowerCase(), text: m[4] }; out.push(cur); }
      else if (cur && ln.trim()) { cur.text += "\n" + ln; }
    });
    return out;
  }
  function transcriptHTML(tail) {
    var es = parseLog(tail);
    if (!es.length) return '<div class="transcript"><div class="hint">no activity yet</div></div>';
    return '<div class="transcript">' + es.map(function (e) {
      var col = ROLE_COL[e.role] || "#9aa5ce";
      var dm = e.text.match(/DECISION:\s*(PASS|NEEDS_FIX|FAIL|REJECT)/);
      var bl = /\bBLOCKER:/.test(e.text);
      var chip = dm ? '<span class="tchip v-' + dm[1] + '">' + dm[1] + "</span>"
                    : (bl ? '<span class="tchip v-BLOCKER">BLOCKER</span>' : "");
      var directive = /\bDIRECTIVE:/.test(e.text);
      return '<div class="tmsg' + (directive ? " directive" : "") + '">' +
        '<div class="thead"><span class="tdot" style="background:' + col + '"></span>' +
        '<span class="trole" style="color:' + col + '">' + esc(cap(e.role)) + "</span>" +
        '<span class="tname">' + esc(e.name) + "</span>" + chip +
        '<span class="ttime">' + relTime(e.ts) + "</span></div>" +
        '<div class="ttext">' + esc(e.text) + "</div></div>";
    }).join("") + "</div>";
  }
  function activityHTML(detail) {
    if (!detail) return "";
    var mode = logMode();
    var body = (mode === "raw")
      ? '<div class="logtail">' + (detail.log_tail || []).map(esc).join("\n") + "</div>"
      : transcriptHTML(detail.log_tail);
    return '<div class="logbar"><span class="hint">activity</span>' +
      '<div class="seg">' +
      '<button class="logmode-btn' + (mode === "transcript" ? " on" : "") + '" data-mode="transcript">Transcript</button>' +
      '<button class="logmode-btn' + (mode === "raw" ? " on" : "") + '" data-mode="raw">Raw</button>' +
      "</div></div>" + body;
  }

  // ---- spawn (header buttons; same backend as the Terminal Page) ----
  var spawning = false;
  function spawn(agent) {
    if (spawning) return;
    spawning = true;
    api("POST", "/api/terminal/new", { agent: agent }).then(function (j) {
      if (j && j.ok === false) alert("spawn failed: " + (j.error || "?"));
      setTimeout(loadRoster, 350);   // give ptyd a moment to register the new session
    }).finally(function () { spawning = false; });
  }

  // ---- load ----
  function loadRoster() {
    return reapNums()
      .then(function () { return api("GET", "/api/crew/roster", null); })
      .then(function (r) { robots = r.robots || []; renderRoster(); });
  }
  function loadPresets() {
    return api("GET", "/api/crew/presets", null).then(function (r) {
      (r.presets || []).forEach(function (p) { presets[p.code] = p; });
      defaultPreset = r.default || "S5"; renderPresetOptions();
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    el("goal").addEventListener("input", updatePairButton);
    el("send-pair").addEventListener("click", sendPair);
    // Local Arena Box (#btn-toggle-arena): the arena row stays collapsed until this is clicked.
    var arenaBtn = el("btn-toggle-arena"), arenaRow = el("row-box");
    if (arenaBtn && arenaRow) {
      arenaBtn.addEventListener("click", function () {
        var open = !arenaRow.classList.contains("open");
        arenaRow.classList.toggle("open", open);
        arenaBtn.classList.toggle("open", open);
      });
    }
    // header spawn buttons — mouse-click only (Enter/Space would re-fire while typing in a TUI)
    document.querySelectorAll(".spawn button[data-agent]").forEach(function (b) {
      b.addEventListener("click", function (ev) { if (ev.detail === 0) return; b.blur(); spawn(b.dataset.agent); });
      b.addEventListener("keydown", function (ev) { if (ev.key === "Enter" || ev.key === " ") ev.preventDefault(); });
    });
    // crew action buttons (Resume / Close agents / Abort) — delegated, so they survive the 2.5s
    // card re-render; the crew id is read back from data-crew-id, never parsed out of inline JS
    var CREW_ACTS = { resume: "__crewResume", close: "__crewClose", abort: "__crewAbort" };
    document.addEventListener("click", function (ev) {
      var b = ev.target.closest && ev.target.closest("[data-crew-act]");
      var fn = b && CREW_ACTS[b.getAttribute("data-crew-act")];
      if (fn) window[fn](b.getAttribute("data-crew-id"));
    });
    // activity Transcript|Raw toggle — delegated so it survives the 2.5s card re-render
    document.addEventListener("click", function (ev) {
      var b = ev.target.closest && ev.target.closest(".logmode-btn");
      if (!b) return;
      setLogMode(b.dataset.mode);
      pollStatus();   // re-render the cards immediately in the new mode
    });
    loadPresets().then(loadRoster);
    startPolling();   // pollStatus() already refreshes the roster every 2.5s — no separate timer needed
  });
})();

// CREW-MODULE: ✏ CREW ENGINE PROMPT BOXES (S1–S7) — the /crew page's MASTER collapser.
//
// The editor itself (per-preset collapsers, the boxes, and their controls — [Save prompts] per
// preset, [clear] per box, [Load defaults] from the seeded mirror; an edit persists NOTHING until
// Save) is the SHARED module static/crew_prompt_boxes.js — Settings § "Crew boxes" mounts the same
// over the very same API (/api/crew/prompt_boxes) and store, so a box edited here shows up there
// and the other way round. All this block owns is the master panel this page wraps it in.
//
// COLLAPSED by default, and LAZY with it: while the master is shut the page costs exactly what it
// did before the panel existed — the boxes are not even fetched. Re-opening it REFETCHES, so an
// edit made on /settings in the meantime is what you see.
(function () {
  "use strict";
  var LS_MASTER = "crew_prompt_boxes_open";      // master collapser open/closed
  var master = document.getElementById("cpb-master");
  var toggle = document.getElementById("cpb-toggle");
  var host = document.getElementById("cpb-presets");
  if (!master || !toggle || !host || !window.CrewPromptBoxes) return;

  var editor = window.CrewPromptBoxes.mount({
    host: host,
    storeKey: "crew_prompt_boxes_presets",   // {S1:1,…} the per-preset collapsers left open here
  });

  var everOpened = false;
  function currentPresetCode() {
    var sel = document.getElementById("preset");
    return (sel && sel.value) || "S5";
  }
  function setMasterOpen(open) {
    master.classList.toggle("open", open);
    toggle.classList.toggle("active", open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (!open) return;
    // Focus BEFORE the paint: the repaint re-applies the scope as it stands when the fetch returns,
    // so a click on All Presets while the boxes load is not undone by it.
    editor.setScope(currentPresetCode(), true);
    if (everOpened) editor.reload();   // re-open = refetch (the store may have changed)
    else { everOpened = true; editor.load(); }
  }

  // The drawer starts CLOSED on EVERY page load — even when it was left open last time (the card).
  // (LS_MASTER is still written and read so an explicit-open record survives; nothing honours it on
  // load, on purpose. tests/test_crew_prompt_boxes_api.py pins this read and is not this card's to edit.)
  var remembered = false;
  try { remembered = localStorage.getItem(LS_MASTER) === "1"; } catch (_) {}
  var startOpen = false;
  setMasterOpen(startOpen);   // default COLLAPSED — nothing sits between the deck and the roster

  toggle.addEventListener("click", function () {
    var open = !master.classList.contains("open");
    setMasterOpen(open);
    try { localStorage.setItem(LS_MASTER, open ? "1" : "0"); } catch (_) {}
  });

  // crew.js's onPresetChange calls this: a Scenario Preset switch snaps the drawer to Focused on
  // the new preset (open its row, close the rest), so S5 -> S1 -> S2 -> S3 never leaves leftovers.
  window.__crewPromptBoxes = { setScope: function (code) { editor.setScope(code, true); } };
})();

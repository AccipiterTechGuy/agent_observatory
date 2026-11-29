/* agent_observatory — frontend client (vanilla JS, no build step, no CDN).
 *
 * Wiring / endpoints (read-only; the server NEVER mutates anything):
 *   WS  /ws                       -> {Ready:true}, then {type:"snapshot",units:[...]},
 *                                    then deltas {type:"upsert"|"remove", id, payload}
 *   GET /api/sessions             -> {units:[unit.to_dict()...], generated_at}
 *   GET /api/sessions/{id}        -> {unit, timeline:[{ts,role,name,text}], audit_md, pane:{lines}}
 *   GET /api/pane/{addr}?lines=30 -> {addr, lines:[...]}
 *
 * unit.to_dict() shape (from observatory/model.py UnitOfWork):
 *   { id, kind:"pair"|"workflow", goal, status_col, coder, auditor,
 *     latest_verdict:{kind,ts}|null, caught_up, created_at, updated_at,
 *     pane:{addr,pane_id,state}|null, agents:[...], agents_running, agents_done }
 *
 * Times are rendered in the viewer's local time zone (the browser's own setting).
 */
(function () {
  "use strict";

  // AWAITED POLL TIMER (capacity card 2): run fn, wait for the call it starts to finish, and only
  // then schedule the next one. setInterval fired on a fixed beat whether or not the previous poll
  // had answered, so a slow server got a growing pile of overlapping requests from every open tab.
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

  const COLUMNS = ["running", "awaiting_audit", "needs_fix", "done", "stale"];
  const VERDICT_KINDS = ["PASS", "NEEDS_FIX", "FAIL", "BLOCKER", "QUESTION", "ESCALATE"];

  // -------------------------------------------------------------- helpers
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  // Render an ISO timestamp as local wall-clock time + the live time-zone abbreviation.
  // No zone is named: Intl uses the browser's own, and the abbreviation follows daylight
  // saving (e.g. EET in winter, EEST in summer) instead of being fixed year-round.
  function fmtLocalTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    try {
      const parts = new Intl.DateTimeFormat("en-GB", {
        year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hour12: false,
        timeZoneName: "short",
      }).formatToParts(d);
      const get = (t) => { const p = parts.find((x) => x.type === t); return p ? p.value : ""; };
      const tz = get("timeZoneName");
      return (get("day") + "/" + get("month") + "/" + get("year") +
        ", " + get("hour") + ":" + get("minute") + " " + tz).trim();
    } catch (e) {
      return d.toISOString();
    }
  }
  function ago(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    let s = Math.floor((Date.now() - d.getTime()) / 1000);
    const fut = s < 0; if (fut) s = -s;
    let out;
    if (s < 60) out = s + "s";
    else if (s < 3600) out = Math.floor(s / 60) + "m";
    else if (s < 86400) out = Math.floor(s / 3600) + "h";
    else out = Math.floor(s / 86400) + "d";
    return fut ? "in " + out : out + " ago";
  }

  // Compact duration for "how long in the current state" (e.g. 2m13s, 5m, 1h04m).
  function dur(s) {
    if (s == null || isNaN(s)) return "";
    s = Math.max(0, Math.floor(s));
    if (s < 60) return s + "s";
    if (s < 3600) { const m = Math.floor(s / 60), r = s % 60; return r ? m + "m" + r + "s" : m + "m"; }
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    return h + "h" + (m < 10 ? "0" + m : m) + "m";
  }
  // The operator-facing label tracks the server's CANONICAL visual_state (the SAME source the avatar
  // video uses) — NOT the raw sensing state. So a freshly-prompted pane reads "thinking" then
  // "working" instead of the internal "waiting"/"idle" tail-settle states (which made the label
  // disagree with the avatar: video showed thinking while the text said waiting).
  function visualWord(vs) {
    vs = (vs || "").toLowerCase();
    if (vs === "working")  return "working";
    if (vs === "thinking") return "thinking";
    if (vs === "waiting")  return "asking you";   // visual 'waiting' = the agent needs the operator
    if (vs === "finished") return "finished";
    if (vs === "idle" || vs === "long_idle") return "idle";
    return "";
  }
  // The CSS state class (colour) for a tile, also from visual_state: thinking gets the --wait var (its
  // own amber tone, distinct from working's green --proc), working/finished=PROCESSING(--proc), the
  // visual 'waiting'(=asking)=ASKING(--ask), everything else=IDLE(--idle).
  function visualCls(t) {
    const vs = ((t && t.visual_state) || "").toLowerCase();
    if (vs === "thinking") return "THINKING";
    if (vs === "working" || vs === "finished") return "PROCESSING";
    if (vs === "waiting") return "ASKING";
    return "IDLE";
  }
  // "working 2m13s" / "thinking 5s" / "idle 5m" — visual word + how long it's held (visual duration).
  function stateLabel(t) {
    const w = visualWord(t && t.visual_state);
    if (!w) return "";
    const d = dur(t && (t.visual_since_s != null ? t.visual_since_s : t.since_s));
    return d ? w + " " + d : w;
  }

  // Every agent runtime the suite spawns — the ONE list the UI classifies a pane/session kind
  // against (the kind badge, the History strip's chat badge, the Closed Sessions agent chip).
  // A kind that is NOT here (a shell, an unknown runtime) gets the neutral fallback everywhere.
  const AGENT_KINDS = ["claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok", "wavefront", "kimi"];

  // ------------------------------------------------------ THE SEND SUCCEEDED, THE TRANSCRIPT MAY NOT HAVE
  // `chat_history_skipped` is the store telling us it refused the turn — the chat file is at its
  // size cap, or the rescue queue also refused it. `ok` deliberately stays true (a full chat must
  // not turn every send into a 500), so without this the operator is told "sent ✓" for a turn that
  // is not in their transcript. The API has carried the field since Phase 5 item 3.
  //
  // ONE IMPLEMENTATION, BECAUSE THERE ARE THREE CALLERS. Every place that posts to
  // `/api/pane/{addr}/send` can receive this field — the live composer, the Talk composer, and
  // `answerPrompt`. The first version of this fix was written INLINE into one of them, and the
  // test that was supposed to prove it asserted a substring against the whole 6k-line file, so it
  // passed while two of the three still said "sent ✓". `tests/test_item3_ui_half.py` now finds the
  // callers by scanning for the endpoint and drives every one of them.
  //
  // `base` is the caller's own success wording ("sent ✓", "answered ✓"); a lost turn is `bad` and
  // a queued one is `busy` (the amber class — `.composer-status` styles ok/bad/busy and nothing
  // else, so a "warn" class would render as unstyled body text).
  function sendNotice(d, base) {
    // SUBMIT VERIFICATION (run 2026-08-16_0001): the send door now proves a text+enter message
    // actually LEFT the composer (ledger event + composer-cleared screen check, with bounded
    // retry Enters — observatory/actions._verify_submit). `submitted:false` means the text is
    // sitting in the pane's composer as unsubmitted lint — the merged-prompt bug — and MUST
    // outrank every other notice: a turn that never entered the session has no transcript
    // status worth reporting.
    if (d && d.submitted === false) {
      return { msg: "NOT SUBMITTED — " + (d.submit_error || "no evidence the message entered the session"), cls: "bad" };
    }
    const skipped = (d && d.chat_history_skipped) || [];
    if (!skipped.length) return { msg: base, cls: "ok" };
    const lost = skipped.filter((s) => !s.queued).length;
    return lost
      ? { msg: base + " — NOT saved to the transcript (" + skipped[0].reason + ")", cls: "bad" }
      : { msg: base + " — transcript deferred (" + skipped[0].reason + ", queued)", cls: "busy" };
  }

  // PATCH a chat's operator display NAME (empty clears it → the row falls back to its automatic
  // label). Shared: the live History strip's ✎ and the Closed Sessions rows' ✎ both call it.
  async function saveChatName(chatId, name) {
    const r = await fetch("/api/chat_history/" + encodeURIComponent(chatId), {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: name }),
    });
    const d = await r.json().catch(() => ({}));
    if (!(r.ok && d.ok)) throw new Error(d.error || ("rename failed (" + r.status + ")"));
    return d.name || "";
  }

  // ------------------------------------------------------ shared ROW ACTIONS (✕ delete / ✎ rename)
  // ONE implementation of the two per-row controls, used by the live page's History strip AND by
  // the Closed Sessions rows. Only the endpoint work differs (a chat vs a whole session), so the
  // interaction — the two-step ARM, the "editing never selects the row" guard, the Enter/Esc
  // keys — is defined here once instead of copied per page.

  //: a ✕ stays ARMED for this long; the timeout disarms it (a stray first click is harmless).
  const DEL_ARM_MS = 3500;

  // Two-step ✕: first click ARMS (✓?), a second click within DEL_ARM_MS runs `onDelete`, and the
  // arm times out on its own. `stopPropagation` so arming never selects the row; the button is
  // disabled while the delete is in flight, and re-enabled (with `onError`) if it rejects.
  // `disabled: true` renders an inert ✕ carrying `disabledTitle` (e.g. a still-live pane).
  function makeArmedDeleteBtn(opts) {
    opts = opts || {};
    const title = opts.title || "delete this history";
    const btn = el("button", "ch-del", "✕");
    if (opts.disabled) {
      btn.disabled = true;
      btn.title = opts.disabledTitle || title;
      return btn;
    }
    btn.title = title;
    let armed = false, timer = null;
    const disarm = () => {
      armed = false; btn.classList.remove("armed"); btn.textContent = "✕"; btn.title = title;
      if (timer) { clearTimeout(timer); timer = null; }
    };
    btn.addEventListener("click", async (ev) => {
      ev.stopPropagation();                 // don't also select the row
      if (!armed) {
        armed = true; btn.classList.add("armed"); btn.textContent = "✓?";
        btn.title = "click again to delete — or wait to cancel";
        timer = setTimeout(disarm, DEL_ARM_MS);
        return;
      }
      disarm();
      btn.disabled = true;
      try {
        await opts.onDelete();
      } catch (e) {
        btn.disabled = false;
        if (opts.onError) opts.onError(String((e && e.message) || e || "delete failed"));
      }
    });
    return btn;
  }

  // Inline rename: replaces `titleEl` with an input + ✓/✕, saves on Enter/✓/blur, cancels on
  // Esc/✕. The editor swallows clicks so editing never selects the row, and `save` is only
  // called with the operator's raw value (empty = clear the name). `refresh` runs after either
  // outcome — the editor is removed FIRST, so a caller's "skip while editing" render guard has
  // already lifted by then.
  function beginInlineRename(opts) {
    opts = opts || {};
    const titleEl = opts.titleEl;
    if (!titleEl || !titleEl.parentNode) return;
    const wrap = el("div", "ch-edit-row");
    const input = el("input", "ch-name-edit");
    input.type = "text";
    input.maxLength = opts.maxLength || 80;
    input.value = (opts.value && opts.value.trim()) ? opts.value : "";
    input.placeholder = opts.placeholder || "name this chat… (empty clears)";
    const okBtn = el("button", "ch-edit-ok", "✓");
    okBtn.title = "save name (Enter)";
    const noBtn = el("button", "ch-edit-cancel", "✕");
    noBtn.title = "cancel (Esc)";
    wrap.appendChild(input); wrap.appendChild(okBtn); wrap.appendChild(noBtn);
    wrap.addEventListener("click", (ev) => ev.stopPropagation());   // editing never selects the row
    titleEl.replaceWith(wrap);
    input.focus();
    input.select();
    let done = false;
    const refresh = opts.refresh || function () {};
    const commit = async (save) => {
      if (done) return; done = true;
      // Remove the editor FIRST so the caller's "skip while editing" guard no longer fires and the
      // row collapses back to its title immediately (don't wait for a page reload).
      if (wrap.parentNode) wrap.remove();
      if (!save) { refresh(); return; }   // cancel → re-render original
      try {
        await opts.save(input.value);
      } catch (e) {
        if (opts.onError) opts.onError(String((e && e.message) || e || "rename failed"));
      }
      refresh();
    };
    input.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") { ev.preventDefault(); commit(true); }
      else if (ev.key === "Escape") { ev.preventDefault(); commit(false); }
    });
    input.addEventListener("blur", () => commit(true));   // click truly elsewhere = save
    // Buttons fire on mousedown + preventDefault so the input's blur-save can't beat them
    // (mousedown precedes blur; preventDefault keeps focus). ✓ saves, ✕ cancels.
    okBtn.addEventListener("mousedown", (ev) => { ev.preventDefault(); ev.stopPropagation(); commit(true); });
    noBtn.addEventListener("mousedown", (ev) => { ev.preventDefault(); ev.stopPropagation(); commit(false); });
  }

  // ✎ button: opens `beginInlineRename` on the row it belongs to, never selecting the row.
  function makeRenameBtnFor(title, open) {
    const btn = el("button", "ch-ren", "✎");
    btn.title = title;
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();                          // don't select the row
      open(btn);
    });
    return btn;
  }

  function wireRestartButtons() {
    wireSettings();   // colors panel lives in the same header; wire it wherever present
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

  // -------------------------------------------------------------- WS client (shared)
  // Maintains a live connection with exp-backoff reconnect (1/2/4/8s) and re-hydrates
  // the board via GET /api/sessions on every (re)connect so a dropped delta self-heals.
  function makeWsClient(handlers) {
    const backoff = [1000, 2000, 4000, 8000];
    let attempt = 0;
    let ws = null;
    let closedByUs = false;

    function setStatus(state, label) {
      const pill = document.getElementById("ws-pill");
      const lbl = document.getElementById("ws-label");
      if (pill) pill.className = "ws " + state;
      if (lbl) lbl.textContent = label;
    }

    function connect() {
      setStatus("connecting", attempt === 0 ? "connecting…" : "reconnecting…");
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      try {
        ws = new WebSocket(proto + "//" + location.host + "/ws");
      } catch (e) {
        scheduleReconnect();
        return;
      }

      ws.onopen = function () {
        attempt = 0;
        setStatus("live", "live");
        // Re-hydrate from the authoritative snapshot endpoint (covers missed deltas).
        if (handlers.onReconnect) handlers.onReconnect();
      };

      ws.onmessage = function (ev) {
        let msg;
        try { msg = JSON.parse(ev.data); } catch (e) { return; }
        if (!msg || typeof msg !== "object") return;
        if (msg.Ready === true) return;                       // handshake
        if (msg.type === "snapshot") { if (handlers.onSnapshot) handlers.onSnapshot(msg.units || []); return; }
        if (msg.type === "upsert")  { if (handlers.onUpsert)  handlers.onUpsert(msg.id, msg.payload); return; }
        if (msg.type === "remove")  { if (handlers.onRemove)  handlers.onRemove(msg.id); return; }
      };

      ws.onclose = function () {
        if (closedByUs) return;
        setStatus("down", "disconnected");
        scheduleReconnect();
      };
      ws.onerror = function () { try { ws.close(); } catch (e) {} };
    }

    function scheduleReconnect() {
      const delay = backoff[Math.min(attempt, backoff.length - 1)];
      attempt += 1;
      setStatus("down", "retry " + Math.round(delay / 1000) + "s");
      setTimeout(connect, delay);
    }

    connect();
    return {
      close: function () { closedByUs = true; try { ws && ws.close(); } catch (e) {} },
    };
  }

  // -------------------------------------------------------------- Live page (session viewer)
  // Pane-centric under the hood: the left list is every open pane, while the right side
  // prefers the agent transcript. Raw PTY capture is only a fallback for non-agent panes.
  function startLive(opts) {
    wireRestartButtons();
    opts = opts || {};
    const paneLines = opts.paneLines || 200;
    const paneScrollback = opts.paneScrollback || 400;
    const reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)");
    const motionReduced = () => !!(reduceMotion && reduceMotion.matches);

    const listEl = document.getElementById("term-list");
    const avatarSizeEl = document.getElementById("avatar-size");
    const screenEl = document.getElementById("term-screen");
    const titleEl = document.getElementById("tv-title");
    const addrEl = document.getElementById("tv-addr");
    const refreshEl = document.getElementById("tv-refresh");
    const stateEl = document.getElementById("tv-state");
    const composer = document.getElementById("composer");
    const cInput = document.getElementById("composer-input");
    const cStatus = document.getElementById("composer-status");
    let attach = null;           // the screenshot composer (static/attach_composer.js), mounted below
    const heroEl = document.getElementById("tv-hero");   // animated bot for the selected pane
    let heroVideo = null, heroImg = null, heroKey = "";

    // Avatar density is a local display preference: it never changes gallery media or
    // server state. Keep the accepted values explicit so stale/tampered storage cannot
    // inject an arbitrary data attribute into the page.
    const avatarSizes = ["default", "two-thirds", "half", "mini", "hidden"];
    let avatarSize = (function () {
      try {
        const saved = localStorage.getItem("obs.live.avatarSize") || "default";
        return avatarSizes.indexOf(saved) >= 0 ? saved : "default";
      } catch (e) { return "default"; }
    })();
    function applyAvatarSize(value, persist) {
      avatarSize = avatarSizes.indexOf(value) >= 0 ? value : "default";
      if (listEl) listEl.dataset.avatarSize = avatarSize;
      if (avatarSizeEl) avatarSizeEl.value = avatarSize;
      if (persist) {
        try { localStorage.setItem("obs.live.avatarSize", avatarSize); } catch (e) {}
      }
    }
    applyAvatarSize(avatarSize, false);
    if (avatarSizeEl) avatarSizeEl.addEventListener("change", () => {
      applyAvatarSize(avatarSizeEl.value, true);
    });

    let terminals = [];        // last /api/terminals payload
    let loopEngineEnabled = false;  // top-level loop_engine_enabled from /api/terminals
    let selPaneId = null;      // selected pane_id ("%18")
    let selAddr = null;        // its address (for display)
    let userScrolled = false;  // pause auto-scroll if the operator scrolled up
    let emptyArtworkVideo = null;
    let emptyArtworkUnmute = null;
    function clearArtworkUnmute() {
      if (!emptyArtworkUnmute) return;
      document.removeEventListener("pointerdown", emptyArtworkUnmute, true);
      document.removeEventListener("keydown", emptyArtworkUnmute, true);
      emptyArtworkUnmute = null;
    }
    function stopEmptyArtwork() {
      clearArtworkUnmute();
      if (emptyArtworkVideo) emptyArtworkVideo.pause();
      emptyArtworkVideo = null;
    }
    window.addEventListener("pagehide", stopEmptyArtwork);
    // transcript filter: Conversation (default) vs All (persisted). Unset => Conversation.
    let showTools = (function () { try { return localStorage.getItem("obs.txtools") === "1"; } catch (e) { return false; } })();
    const lastTranscriptByPane = new Map(); // pane_id|mode -> {lines, source}
    const transcriptCacheKey = (paneId) => String(paneId || "") + "|" + (showTools ? "all" : "conversation");
    // pane_id -> wall-clock secs of the operator's LAST interaction (message send / inject). Folded
    // into the list ordering so a pane you just messaged jumps to the TOP immediately, without
    // waiting for the agent to start/finish its turn. Cleared on reload (then falls back to the
    // agent's own finished_s / created_at recency).
    const lastInteract = new Map();
    // Drop the per-pane caches of panes that are gone (ptyd ids are never reused, so a stale entry
    // is pure leak — up to a few thousand transcript lines each for the life of the tab).
    function pruneGonePaneCaches(seen) {
      lastInteract.forEach((_, pid) => { if (!seen.has(pid)) lastInteract.delete(pid); });
      lastTranscriptByPane.forEach((_, key) => {
        if (!seen.has(key.slice(0, key.lastIndexOf("|")))) lastTranscriptByPane.delete(key);
      });
    }
    function markInteract(paneId) {
      if (!paneId) return;
      lastInteract.set(String(paneId), Date.now() / 1000);
      try { renderList(); } catch (e) {}   // re-sort now so the row moves up immediately
    }

    // strip a leading TUI spinner glyph (✳ ⠐ ⣽ …) + space from the pane title.
    function cleanTitle(t) {
      return String(t || "").replace(/^[✀-➿⠀-⣿✨✳·\*●\s]+/, "").trim();
    }
    // A pane running a shell is either a real shell OR an agent that quit back to its
    // launching shell (these panes are `bash -> claude`; `/exit` drops to bash). Either
    // way it is NOT a live agent, so we must not label it with the agent's stale title.
    const SHELLS = ["bash", "-bash", "zsh", "-zsh", "sh", "fish", "dash", "ash", "ksh", "tcsh", "csh"];
    function isShell(cmd) { return SHELLS.indexOf(String(cmd || "").toLowerCase()) >= 0; }
    function labelFor(t) {
      // window suffix only when it ADDS info (don't echo the command name back, e.g. "claude · claude")
      const win = (t.window_name && t.window_name !== t.command) ? " · " + t.window_name : "";
      if (t.dead) return "✕ crashed (" + (t.command || "pane") + ")";
      if (isShell(t.command)) {
        // shell (or an agent that exited back to its shell) — label by shell + window,
        // NOT the leftover agent title, so it isn't mistaken for a live agent.
        return (t.command || "shell") + win;
      }
      const ttl = cleanTitle(t.title);
      if (t.goal) return t.goal;
      if (t.pane_tag) return String(t.pane_tag);   // Hermes: "hermes · LOCAL LLM · <model>"
      if (ttl) return ttl;
      return (t.command || "pane") + win;
    }

    // The kind badge: prefer the friendly agent kind over a launcher alias (e.g. command "agy" ->
    // "antigravity"), so the chip reads like the other runtimes (claude/codex/…). Falls back to the
    // raw command for shells / unknown runtimes.
    const KIND_BADGE_AGENTS = AGENT_KINDS;   // module-scope: the ONE agent-kind list
    function cmdBadge(t) {
      // A Hermes pane's badge is what it really runs ("hermes · LOCAL LLM · strata-qwen38"),
      // straight from /api/terminals' pane_tag — the same tag its Terminal tile header shows.
      if (t && t.pane_tag && !t.dead) return String(t.pane_tag);
      const cmd = String((t && t.command) || "");
      const kind = String((t && t.agent_kind) || "");
      if (kind && KIND_BADGE_AGENTS.indexOf(kind.toLowerCase()) >= 0
          && kind.toLowerCase() !== cmd.toLowerCase()) {
        return kind;
      }
      return cmd;
    }

    function setCStatus(msg, cls) {
      if (!cStatus) return;
      cStatus.textContent = msg || "";
      cStatus.className = "composer-status" + (cls ? " " + cls : "");
    }

    function showPhoto(video, img) {
      try { video.pause(); } catch (e) {}
      video.style.display = "none";
      img.style.display = "block";
    }
    function loadResolvedMedia(video, img, media) {
      media = media || {};
      const photo = media.photo_url || "";
      const clip = media.video_url || "";
      img.src = photo;
      img.style.display = "block";
      video.poster = photo;
      showPhoto(video, img);
      video.removeAttribute("src");
      if (!clip || motionReduced()) return;
      video.src = clip;
      video.style.display = "block"; // layered above, but photo remains until play resolves
      video.addEventListener("canplay", function promote() {
        video.removeEventListener("canplay", promote);
        let played;
        try { played = video.play(); } catch (e) { return showPhoto(video, img); }
        Promise.resolve(played).then(() => {
          if (video.getAttribute("src") === clip) img.style.display = "none";
        }).catch(() => showPhoto(video, img));
      });
      try { video.load(); } catch (e) { showPhoto(video, img); }
    }
    // the larger ANIMATED "hero" bot for the SELECTED pane (plays the .webm clip)
    function ensureHero() {
      if (!heroEl || heroVideo) return;
      heroVideo = document.createElement("video");
      heroVideo.className = "hero-video";
      heroVideo.muted = true; heroVideo.autoplay = true; heroVideo.loop = true;
      heroVideo.playsInline = true; heroVideo.preload = "auto";
      // attributes too (some browsers gate muted-autoplay on the attribute, not just the prop)
      heroVideo.setAttribute("muted", ""); heroVideo.setAttribute("playsinline", "");
      heroVideo.setAttribute("autoplay", ""); heroVideo.setAttribute("loop", "");
      heroImg = document.createElement("img"); heroImg.className = "hero-img"; heroImg.alt = "agent";
      heroVideo.addEventListener("error", () => showPhoto(heroVideo, heroImg));
      heroVideo.addEventListener("stalled", () => setTimeout(() => {
        if (heroVideo.readyState < 3) showPhoto(heroVideo, heroImg);
      }, 2500));
      heroEl.appendChild(heroImg); heroEl.appendChild(heroVideo);
    }
    function updateHero(t) {
      if (!heroEl) return;
      ensureHero();
      if (!t) { heroEl.style.display = "none"; return; }
      heroEl.style.display = "";
      const media = t.media || {};
      const key = [t.media_target_id, t.media_set_id, t.visual_state,
        media.asset_revision, t.pane_id].join("|");
      if (key === heroKey) return;                 // same pane+state -> leave the clip playing
      heroKey = key;
      loadResolvedMedia(heroVideo, heroImg, media);
    }

    // rows PERSIST across polls (keyed by pane_id) so each row's avatar VIDEO keeps
    // looping smoothly — only the text body is rebuilt each refresh, and a clip is
    // swapped only when the state actually changes.
    const rowMap = new Map();   // pane_id -> { row, vid, img, body, lastClip }

    // Stable per-pane NUMBER — single source of truth in pane_num.js (localStorage
    // "obs.pty.num"), shared with the /live_pty grid AND the HoloChat picker so a pane shows
    // the identical number everywhere. (pane_num.js must load before app.js on this page.)
    const paneNum = (pid) => (window.PaneNum ? window.PaneNum.numFor(pid) : 0);
    const pruneNums = (presentSet) => { if (window.PaneNum) window.PaneNum.reap(presentSet); };

    function isLongIdle(t) { return (t.visual_state || "") === "long_idle"; }

    // P0 · a pane we may STOP: a LIVE claude/codex agent (NOT dead, NOT a shell, NOT the
    // grey "local" art bucket). Mirrors the rest of the UI's agentArt() classification.
    function isCodingAgent(t) {
      const c = (t && (t.agent_kind || t.command) || "").toLowerCase();
      return !!t && !t.dead && !isShell(t.command) && (
        ["claude", "codex", "opencode", "qwen", "antigravity", "agy", "hermes", "grok", "kimi"]
          .some((kind) => c.indexOf(kind) >= 0));
    }
    function createRow() {
      const row = el("div", "term-row");
      const avatar = el("div", "tr-avatar");
      const vid = document.createElement("video");
      vid.className = "av-video";
      vid.muted = true; vid.autoplay = true; vid.loop = true; vid.playsInline = true; vid.preload = "auto";
      vid.setAttribute("muted", ""); vid.setAttribute("playsinline", ""); vid.setAttribute("autoplay", ""); vid.setAttribute("loop", "");
      const img = document.createElement("img"); img.className = "av-img"; img.alt = "agent";
      vid.addEventListener("error", () => showPhoto(vid, img));
      vid.addEventListener("stalled", () => setTimeout(() => {
        if (vid.readyState < 3) showPhoto(vid, img);
      }, 2500));
      avatar.appendChild(img); avatar.appendChild(vid);
      const body = el("div", "tr-body");
      row.appendChild(avatar); row.appendChild(body);
      row.addEventListener("click", () => select(row.dataset.pane, row.dataset.addr || null));
      return { row, avatar, vid, img, body, lastClip: undefined };
    }

    function updateRow(rec, t) {
      const row = rec.row;
      row.dataset.pane = t.pane_id || "";
      row.dataset.addr = t.addr || "";
      const stUp = (t.state || "").toUpperCase();
      row.className = "term-row"
        + (t.pane_id === selPaneId ? " sel" : "")
        + (t.active ? " active-pane" : "")
        + (t.dead ? " dead" : "")
        + (stUp === "ASKING" ? " asking" : "");

      const media = t.media || {};
      const vs = t.visual_state || "idle";
      const key = [t.media_target_id, t.media_set_id, vs, media.asset_revision].join("|");
      rec.avatar.className = "tr-avatar" + (!media.video_url && !t.dead ? " m-" + vs : "");
      if (key !== rec.lastClip) {
        rec.lastClip = key;
        loadResolvedMedia(rec.vid, rec.img, media);
      }

      // text body — cheap to rebuild each poll; does NOT touch the avatar video
      const body = rec.body;
      body.textContent = "";
      const top = el("div", "tr-top");
      const st = (t.state || "").toUpperCase();
      const dot = el("span", "pane-state inline " + (st || "NA"));
      dot.appendChild(el("span", "dot"));
      top.appendChild(dot);
      const numEl = el("span", "tr-num", String(paneNum(t.pane_id)));
      numEl.title = "panel " + paneNum(t.pane_id);
      top.appendChild(numEl);
      const addrShort = t.addr ? "#" + String(t.addr).replace(/^[%#]/, "").slice(0, 4) : "?";
      const addrEl = el("span", "tr-addr", addrShort);
      if (t.addr) addrEl.title = t.addr;   // full id on hover
      top.appendChild(addrEl);
      top.appendChild(el("span", "tr-cmd", cmdBadge(t)));
      if (t.dead) top.appendChild(el("span", "tr-tag dead", "crashed"));
      else if (st === "ASKING") top.appendChild(el("span", "tr-tag ask", "❓ needs you"));
      else if (isShell(t.command)) top.appendChild(el("span", "tr-tag shell", "shell"));
      if (!t.dead) {
        const li = isLongIdle(t);
        const sl = li ? ("long idle " + (dur(t.since_s) || "")).trim() : stateLabel(t);
        if (sl) top.appendChild(el("span", "tr-dur " + (li ? "LONGIDLE" : visualCls(t)), sl));
      }
      if (t.active) top.appendChild(el("span", "tr-active", "active"));
      // keep-alive (Cli_loop_Engine) tag — enroll/unenroll this pane. Disabled when the engine is off.
      if (!t.dead) {
        const ka = !!t.keep_alive;
        const on = loopEngineEnabled && ka;
        const tag = el("span", "tr-tag keepalive" + (on ? " on" : ""), on ? "✓ keep-alive" : "keep-alive");
        if (!loopEngineEnabled) {
          tag.classList.add("off");
          tag.title = "engine offline — enable in Settings";
        } else {
          // An OWNED pane (a crew/train/Space Hub run drives it) is skipped by auto-enrol on purpose — its own
          // engine decides when it speaks next, so a role pane idle at its composer is waiting its
          // turn, not stuck. Say so, and say that ticking it is a deliberate override.
          const owner = t.keep_alive_owner || "";
          if (owner && !ka) {
            tag.classList.add("owned");
            tag.title = "skipped: a running " + owner + " drives this pane — click to override";
          } else if (owner) {
            tag.title = "keep-alive ON (explicit override of " + owner + " ownership) — click to stop";
          } else {
            tag.title = ka ? "keep-alive ON — click to stop" : "click to keep this pane alive";
          }
          tag.style.cursor = "pointer";
          tag.addEventListener("click", (ev) => { ev.stopPropagation(); toggleKeepAlive(t.pane_id, !ka); });
        }
        top.appendChild(tag);
      }
      body.appendChild(top);
      // only show the label line when it adds info beyond the badge already shown above (don't echo
      // the kind back, e.g. badge "antigravity" + label "antigravity")
      const lbl = labelFor(t);
      const badgeText = cmdBadge(t);
      if (lbl && lbl !== (t.command || "") && lbl.toLowerCase() !== badgeText.toLowerCase()) {
        body.appendChild(el("div", "tr-label", lbl));
      }
      const sub = el("div", "tr-sub");
      const lblClean = String(lbl || "").trim().toLowerCase();
      if (t.session_id) {
        const sidClean = String(t.session_id || "").trim().toLowerCase();
        if (sidClean !== lblClean || lblClean === String(t.command || "").trim().toLowerCase()) {
          sub.appendChild(el("span", "tr-sid", t.session_id));
        }
      } else if (t.window_name) {
        const winClean = cleanTitle(t.window_name).toLowerCase();
        const cmdClean = cleanTitle(t.command).toLowerCase();
        const winDisplayClean = String(t.window_name).trim().toLowerCase();
        if (winClean !== cmdClean && winDisplayClean !== lblClean) {
          sub.appendChild(el("span", "tr-win", t.window_name));
        }
      }
      if (sub.childNodes.length) body.appendChild(sub);
    }

    function renderList() {
      if (!listEl) return;
      if (!terminals.length) {
        listEl.textContent = "";
        rowMap.clear();
        pruneGonePaneCaches(new Set());
        listEl.appendChild(el("div", "empty-note", "no open panes"));
        return;
      }
      const note = listEl.querySelector(".empty-note");
      if (note) note.remove();
      const seen = new Set();
      // Order: ASKING (needs you) first, then WORKING (PROCESSING), then the rest by
      // most-recent ACTIVITY — the later of "when it last finished a turn" and "when it was
      // created" — so a NEWLY OPENED pane lands at the TOP (not buried at the bottom), while a
      // pane that just finished still floats up. Both inputs are stable (created_at never
      // changes; finished_s only flips on a real PROCESSING->done transition, not the
      // IDLE<->WAITING footer flicker), so rows don't jitter. Dead panes sink to the bottom.
      const ordered = orderedPanes(terminals);
      ordered.forEach((t) => {
        const pid = t.pane_id;
        seen.add(pid);
        let rec = rowMap.get(pid);
        if (!rec) { rec = createRow(); rowMap.set(pid, rec); }
        updateRow(rec, t);
        listEl.appendChild(rec.row);   // moves existing node -> preserves order, keeps video alive
      });
      rowMap.forEach((rec, pid) => {
        if (!seen.has(pid)) {
          try { rec.vid.pause(); } catch (e) {}
          if (rec.row.parentNode) rec.row.parentNode.removeChild(rec.row);
          rowMap.delete(pid);
        }
      });
      pruneNums(seen);   // free numbers of panes that are gone, so they can be reused
      pruneGonePaneCaches(seen);
    }

    function renderViewHead() {
      const t = terminals.find((x) => x.pane_id === selPaneId);
      if (!t) {
        if (titleEl) titleEl.textContent = "select a live session";
        if (addrEl) addrEl.textContent = "";
        if (stateEl) stateEl.style.display = "none";
        updateHero(null);
        // Keep the same empty view across polls so its one-shot clip never restarts.
        const artwork = screenEl && screenEl.querySelector(".tx-empty-art");
        if (screenEl && (!artwork || (!terminals.length && !artwork.querySelector("video")))) {
          renderPlainScreen(terminals.length ? "— no terminal selected —" : "— no workers running —", false, true);
        }
        return;
      }
      updateHero(t);
      if (titleEl) titleEl.textContent = labelFor(t);
      if (addrEl) addrEl.textContent = (t.addr || "") + (t.pane_id ? "  " + t.pane_id : "");
      if (refreshEl) {
        if (t.dead) refreshEl.textContent = "crashed — ✕ close to remove";
        else if (isShell(t.command)) refreshEl.textContent = "shell · no agent running";
        else refreshEl.textContent = "auto-refresh";
      }
      if (stateEl) {
        const st = (t.state || "").toUpperCase() || "NA";
        stateEl.style.display = "";
        stateEl.className = "pane-state " + visualCls(t);
        const lbl = stateEl.querySelector(".ps-label");
        if (lbl) lbl.textContent = stateLabel(t) || (t.state || "").toLowerCase() || "—";
      }
    }

    function showComposer(on) {
      if (composer) composer.style.display = on ? "" : "none";
    }

    function select(paneId, addr) {
      if (!paneId) return;
      const switching = selPaneId !== paneId;
      selPaneId = paneId;
      selAddr = addr || null;
      userScrolled = false;
      // reflect selection immediately
      document.querySelectorAll(".term-row").forEach((r) =>
        r.classList.toggle("sel", r.dataset.pane === paneId));
      renderViewHead();
      showComposer(true);
      if (attach) attach.syncDraft();
      setCStatus("");
      if (typeof updateInjectButtons === "function") updateInjectButtons();  // Inject targets selPaneId
      if (switching) {
        // The prompt bar belongs to the pane it was parsed from: hide it on a switch so the
        // previous pane's question/options can never answer into the newly selected pane.
        const pbar = document.getElementById("prompt-bar");
        if (pbar) pbar.style.display = "none";
      }
      if (switching && screenEl) {
        // Never leave the PREVIOUS pane's transcript under the new pane's header while
        // the (possibly slow) session_log fetch is in flight — that read as a cross-pane
        // chat leak. Blank to a loading state; refreshScreen repaints when its data lands.
        screenEl.dataset.renderKey = "";
        renderPlainScreen("(loading transcript…)", false);
      }
      refreshScreen();
      refreshPrompt();
      refreshChanges();
    }

    // Independent "Modified code" panel below the terminal: read-only git diff of the
    // selected pane's agent cwd. Grows the page; never touches the terminal/composer.
    async function refreshChanges() {
      const sec = document.getElementById("changes");
      const body = document.getElementById("changes-body");
      const meta = document.getElementById("ch-meta");
      if (!sec || !body) return;
      if (!selPaneId) { sec.hidden = true; return; }
      try {
        const r = await fetch("/api/pane/" + encodeURIComponent(selPaneId) + "/changes", { cache: "no-store" });
        if (!r.ok) { sec.hidden = true; return; }
        const d = await r.json();
        if (!d.ok || !d.repo) { sec.hidden = true; return; }   // not a git repo -> no panel
        sec.hidden = false;
        const nfiles = (d.files || []).length;
        // Title + meta reflect whether the diff is SCOPED to this agent's own edits
        // (from its transcript) or the full shared working tree (e.g. a Codex pane).
        const titleEl = document.querySelector("#changes .ch-title");
        if (titleEl) titleEl.textContent = d.scoped ? "Modified code — this agent" : "Modified code — working tree (shared cwd)";
        if (meta) {
          meta.textContent = d.scoped
            ? (d.cwd || "") + " · " + nfiles + " of this agent's files changed · "
              + (d.edited_total || 0) + " edited this session · HEAD " + (d.head || "")
            : (d.cwd || "") + " · " + nfiles + " changed (shared by all terminals in this cwd) · HEAD " + (d.head || "");
        }
        const fileLine = (f) => (f.status || "?") + "  " + f.path + (f.edits ? "  (this agent: " + f.edits + "×)" : "");
        body.textContent = "";
        const diff = d.diff || "";
        if (!diff.trim()) {
          if (!nfiles) {
            body.appendChild(el("div", "d-muted", d.scoped
              ? "this agent's files are unchanged vs last commit" + (d.edited_total ? " (its " + d.edited_total + " edited file(s) may be committed)" : "")
              : "working tree clean (nothing modified since last commit)"));
            return;
          }
          (d.files || []).forEach((f) => body.appendChild(el("div", "d-file", fileLine(f))));
          return;
        }
        diff.split("\n").forEach((line) => {
          let cls = "d-muted";
          if (/^(diff --git|index |\+\+\+ |--- )/.test(line)) cls = "d-file";
          else if (line.startsWith("@@")) cls = "d-hunk";
          else if (line.startsWith("+")) cls = "d-add";
          else if (line.startsWith("-")) cls = "d-del";
          body.appendChild(el("div", cls, line || " "));
        });
      } catch (e) { /* keep last good */ }
    }

    // Choose which terminal to auto-focus when nothing valid is selected (e.g. on a
    // fresh page load). Priority: ASKING (needs the operator) > most-recently-changed
    // status (just finished / just transitioned, i.e. smallest since_s) > active > first.
    // The ONE ordering for the live list (and the default selection): ASKING first, then WORKING
    // (just-started first), then everyone else by most-recent activity (the later of when YOU last
    // messaged it, when it last finished a turn, and when it was created) — newest at the TOP. Dead
    // panes sink. Both the rendered list and pickDefaultPane use this so the default-selected pane is
    // always the one at the top of the list (the latest), not a separately-computed pick.
    function orderedPanes(list) {
      const nowS = Date.now() / 1000;
      const rank = (t) => {
        if (t.dead) return 3;
        const s = (t.state || "").toUpperCase();
        if (s === "ASKING") return 0;
        if (s === "PROCESSING") return 1;
        return 2;
      };
      const lastActivity = (t) => {
        const finishedAt = (t.finished_s == null) ? 0 : (nowS - t.finished_s);
        const createdAt = (typeof t.created_at === "number") ? t.created_at : 0;
        const interactedAt = lastInteract.get(String(t.pane_id)) || 0;
        return Math.max(finishedAt, createdAt, interactedAt);
      };
      const within = (t) => {
        const r = rank(t);
        if (r === 1) return (t.since_s == null ? 1e12 : t.since_s);   // working: just-started first
        return -lastActivity(t);                                       // newest activity/creation FIRST
      };
      return (list || [])
        .map((t, i) => [t, i])
        .sort((a, b) => (rank(a[0]) - rank(b[0])) || (within(a[0]) - within(b[0]))
                        || (lastActivity(b[0]) - lastActivity(a[0])) || (a[1] - b[1]))
        .map((p) => p[0]);
    }

    function pickDefaultPane(list) {
      const live = (list || []).filter((t) => !t.dead);
      const pool = live.length ? live : (list || []);
      if (!pool.length) return null;
      // The default selection is simply the TOP of the list — the latest pane.
      return orderedPanes(pool)[0] || null;
    }

    function isTranscriptSource(source) {
      source = String(source || "").toLowerCase();
      return source === "claude" || source === "codex" || source === "pty" || source === "wavefront" || source === "opencode" || source === "qwen" || source === "antigravity" || source === "hermes" || source === "grok" || source === "kimi";
    }

    function roleInfo(role, source) {
      role = String(role || "");
      source = String(source || "").toLowerCase();
      if (role === "user") return { label: "You", cls: "user" };
      if (role === "assistant") return {
        label: source === "codex" ? "Codex"
             : source === "wavefront" ? "Local LLM"
             : source === "opencode" ? "opencode"
             : source === "qwen" ? "Qwen"
             : source === "antigravity" ? "Antigravity"
             : source === "hermes" ? "Hermes"
             : source === "grok" ? "Grok"
             : source === "kimi" ? "Kimi"
             : "Claude",
        cls: "assistant",
      };
      return { label: "Transcript", cls: "note" };
    }

    function parseTranscriptLines(lines) {
      const out = [];
      let cur = null;
      const push = () => {
        if (!cur) return;
        while (cur.lines.length && cur.lines[cur.lines.length - 1] === "") cur.lines.pop();
        out.push(cur);
        cur = null;
      };
      (lines || []).forEach((line, idx) => {
        line = String(line == null ? "" : line);
        const m = line.match(/^(?:❯|>)\s+user$|^(?:●|\*)\s+assistant$/);
        if (m) {
          push();
          // ``start`` = the marker line's index in the served stream — the key the parallel
          // ``turns`` stamp array (/api/session_log's .md lane) uses to hang a time chip here.
          cur = { role: line.indexOf("user") >= 0 ? "user" : "assistant", lines: [], start: idx };
          return;
        }
        if (!cur) {
          if (line.trim()) out.push({ role: "note", lines: [line], start: idx });
          return;
        }
        if (line === "" && !cur.lines.length) return;
        cur.lines.push(line);
      });
      push();
      return out;
    }

    // "When said" time chip wiring (2026-07-24): the session_log .md lane carries a parallel
    // ``turns`` array — [{i: <marker-line index in lines>, role, ts: "<YYYY-MM-DD HH:MM:SS zone>"}]
    // — next to the byte-identical marker stream (user stamps are the REAL send-box times). The
    // chip shows HH:MM:SS; the full date + zone stay on the title (hover). PTY-parse lanes omit
    // ``turns`` entirely → no chips (never a guessed time).
    function timeChip(ts) {
      const s = String(ts || "");
      const parts = s.split(/\s+/);
      const hms = (parts.length >= 2 && /^\d{4}-\d{2}-\d{2}$/.test(parts[0])) ? parts[1] : s;
      const chip = el("span", "tx-time-chip", hms);
      chip.title = s;
      return chip;
    }

    // INGRESS PROVENANCE chip: which door a human turn came through, from the same ``turns``
    // array's ``source`` field (chat_history/ingress.py). Only the two contract values render —
    // anything else (absent, or a turn stored before provenance existed) shows NO chip rather
    // than a guessed one. The message text is never touched: the label rides beside the time.
    const SOURCE_LABELS = { observatory_sendbox: "sendbox", direct_terminal: "terminal" };
    function sourceChip(source) {
      const label = SOURCE_LABELS[String(source || "")];
      if (!label) return null;
      const chip = el("span", "tx-src-chip", label);
      chip.title = "sent via " + (label === "sendbox" ? "the Observatory send box"
                                                      : "the pane's own terminal");
      return chip;
    }

    function reflowHermesProseLines(lines) {
      const out = [];
      let cur = "";
      const isStructural = (text) =>
        /^\s*(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+|\|)/.test(text) ||
        /^(?:Layout|Summary|Notes?|Result|Results|Sources?|Recommendation|Recommendations):$/i.test(text.trim());
      const suffixFragments = new Set([
        "s", "t", "e", "d", "ed", "er", "ers", "est", "ing", "ly",
        "al", "ial", "ic", "ive", "ous", "able", "ible", "ion", "tion",
        "sion", "ment", "ness", "tem", "ere", "ere's"
      ]);
      const joinWithoutSpace = (prev, text) => {
        if (!/[A-Za-z0-9]$/.test(prev)) return false;
        if (/^[-‐‑–—]/.test(text)) return true;
        const m = text.match(/^[a-z]+(?:'[a-z]+)?/);
        if (!m) return false;
        const first = m[0].toLowerCase();
        if (suffixFragments.has(first)) return true;
        return first.length === 1 && /[A-Za-z]{3,}$/.test((prev.match(/[A-Za-z]+$/) || [""])[0]);
      };
      const flush = () => {
        if (cur) out.push(cur);
        cur = "";
      };
      (lines || []).forEach((line) => {
        const text = String(line == null ? "" : line).trim();
        if (!text) {
          flush();
          out.push("");
          return;
        }
        if (!cur || isStructural(text) || (/[.!?]$/.test(cur) && /^[A-Z0-9]/.test(text))) {
          flush();
          cur = text;
          return;
        }
        cur += /^[,.;:!?)}\]]/.test(text) || joinWithoutSpace(cur, text) ? text : " " + text;
      });
      flush();
      return out;
    }

    function appendTranscriptBody(parent, lines, source) {
      const sourceKey = String(source || "").toLowerCase();
      const isReflowSource = sourceKey === "hermes" || sourceKey === "grok" || sourceKey === "qwen" || sourceKey === "antigravity" || sourceKey === "kimi";   // full-screen TUIs hard-wrap prose
      let buf = [];
      let inCode = false;
      const flush = () => {
        if (!buf.length) return;
        const cls = inCode ? "tx-code" : "tx-prose";
        const body = (!inCode && isReflowSource ? reflowHermesProseLines(buf) : buf).join("\n");
        parent.appendChild(el("div", cls, body));
        buf = [];
      };
      (lines || []).forEach((line) => {
        line = String(line == null ? "" : line);
        if (/^\s*```/.test(line)) {
          flush();
          inCode = !inCode;
          return;
        }
        if (!inCode && /^\[(tool:|result\])/.test(line)) {
          flush();
          parent.appendChild(el("div", "tx-tool", line));
          return;
        }
        if (!inCode && line === "") {
          flush();
          return;
        }
        buf.push(line);
      });
      flush();
      if (!parent.childNodes.length) parent.appendChild(el("div", "tx-prose empty", " "));
    }

    function appendTerminalLine(parent, cls, text) {
      parent.appendChild(el("div", "tx-line " + cls, text == null ? "" : String(text)));
    }

    function appendAntigravityWord(parent) {
      const word = el("span", "ag-word");
      word.setAttribute("aria-label", "Antigravity");
      const colors = ["ag-blue", "ag-red", "ag-yellow", "ag-green"];
      Array.from("Antigravity").forEach((letter, idx) => {
        const part = el("span", colors[idx % colors.length], letter);
        part.setAttribute("aria-hidden", "true");
        word.appendChild(part);
      });
      parent.appendChild(word);
    }

    function appendTermEdge(parent, cls, label, antigravityBrand) {
      const edge = el("div", "tx-term-edge " + cls);
      const labelEl = el("span", "tx-edge-label");
      if (antigravityBrand) {
        labelEl.appendChild(document.createTextNode("╭─ "));
        appendAntigravityWord(labelEl);
      } else {
        labelEl.textContent = label;
      }
      edge.appendChild(labelEl);
      edge.appendChild(el("span", "tx-edge-fill", ""));
      parent.appendChild(edge);
      return edge;   // the caller may hang a "when said" time chip on the top edge
    }

    function deliveryNotice(delivery) {
      const state = delivery && String(delivery.state || "");
      if (state === "failed") {
        return "delivery failed: the CLI did not accept this submitted turn";
      }
      if (state === "accepted_late") {
        return "delivery accepted late: provider transcript confirmed this turn";
      }
      return "";
    }

    function appendTerminalBlock(parent, block, source, ts, ingressSource, delivery) {
      const info = roleInfo(block.role, source);
      const lines = (block.lines || []).map((line) => String(line == null ? "" : line));
      const sourceCls = "source-" + String(source || "unknown").toLowerCase().replace(/[^a-z0-9_-]/g, "");
      if (block.role === "user") {
        const turn = el("section", "tx-term-turn user");
        const srcChip = sourceChip(ingressSource);
        if (!lines.length) {
          const row = el("div", "tx-term-prompt", "❯");
          if (ts) row.appendChild(timeChip(ts));
          if (srcChip) row.appendChild(srcChip);
          turn.appendChild(row);
        } else {
          lines.forEach((line, idx) => {
            const row = el("div", "tx-term-prompt", (idx ? "  " : "❯ ") + line);
            if (idx === 0 && ts) row.appendChild(timeChip(ts));   // floats right on the first row
            if (idx === 0 && srcChip) row.appendChild(srcChip);
            turn.appendChild(row);
          });
        }
        const notice = deliveryNotice(delivery);
        if (notice) turn.appendChild(el("div", "tx-delivery " + String(delivery.state || ""), notice));
        parent.appendChild(turn);
        return;
      }
      if (block.role === "assistant") {
        const turn = el("section", "tx-term-turn assistant " + sourceCls);
        const topEdge = appendTermEdge(turn, "top", "╭─ " + info.label,
                                       String(source || "").toLowerCase() === "antigravity");
        if (ts) topEdge.appendChild(timeChip(ts));   // right end of the turn's top border
        const body = el("div", "tx-term-body");
        appendTranscriptBody(body, lines, source);
        turn.appendChild(body);
        appendTermEdge(turn, "bottom", "╰─");
        parent.appendChild(turn);
        return;
      }
      const note = el("section", "tx-term-turn note");
      lines.forEach((line) => appendTerminalLine(note, "note", line));
      parent.appendChild(note);
    }

    function renderTranscript(lines, source, turns) {
      stopEmptyArtwork();
      screenEl.textContent = "";
      screenEl.classList.remove("capture");
      screenEl.classList.add("messages");
      const stream = el("div", "tx-stream");
      const blocks = parseTranscriptLines(lines);
      if (!blocks.length) {
        stream.appendChild(el("div", "tx-empty", "no transcript yet"));
        screenEl.appendChild(stream);
        return;
      }
      // marker-line index -> stamp / ingress source, from the session_log ``turns`` array
      // (absent → no chips; the two are independent, so a turn may carry one and not the other)
      const tsByStart = new Map();
      const srcByStart = new Map();
      const deliveryByStart = new Map();
      (Array.isArray(turns) ? turns : []).forEach((t) => {
        if (!t || typeof t.i !== "number") return;
        if (t.ts) tsByStart.set(t.i, t.ts);
        if (t.source) srcByStart.set(t.i, t.source);
        if (t.delivery) deliveryByStart.set(t.i, t.delivery);
      });
      const terminal = el("div", "tx-terminal");
      blocks.forEach((block) => appendTerminalBlock(terminal, block, source,
                                                    tsByStart.get(block.start),
                                                    srcByStart.get(block.start),
                                                    deliveryByStart.get(block.start)));
      appendTerminalLine(terminal, "prompt", "❯");
      stream.appendChild(terminal);
      screenEl.appendChild(stream);
    }

    // The empty-screen artwork. An empty EMPTY_ART_CLIP shows the still poster only.
    const EMPTY_ART_POSTER = "/static/observatory_art/observatory_nro2_all_agents_group.jpg";
    const EMPTY_ART_CLIP = "/static/observatory_art/observatory_nro2_h3_comic_v2_60s_idle.mp4";

    function renderPlainScreen(text, isCapture, isEmptyWaiting) {
      stopEmptyArtwork();
      screenEl.classList.toggle("capture", !!isCapture);
      screenEl.classList.remove("messages");
      // Play the group clip only with no open workers. A new worker waiting for its
      // transcript gets the still artwork; other plain screens retain their text.
      if (isEmptyWaiting) {
        screenEl.textContent = "";
        const wrap = el("div", "tx-empty-art");
        const poster = EMPTY_ART_POSTER;
        if (terminals.length || !EMPTY_ART_CLIP) {
          const img = document.createElement("img");
          img.className = "tx-empty-art-img";
          img.src = poster;
          img.alt = "Agent Observatory robot crew";
          wrap.appendChild(img);
          wrap.appendChild(el("div", "tx-empty-art-caption", text));
          screenEl.appendChild(wrap);
          return;
        }
        const vid = document.createElement("video");
        vid.className = "tx-empty-art-img";
        vid.poster = poster;
        vid.src = EMPTY_ART_CLIP;
        vid.loop = false;
        vid.autoplay = true;
        vid.playsInline = true;
        vid.setAttribute("playsinline", "");
        vid.preload = "auto";
        wrap.appendChild(vid);
        wrap.appendChild(el("div", "tx-empty-art-caption", text));
        screenEl.appendChild(wrap);
        emptyArtworkVideo = vid;
        vid.addEventListener("ended", clearArtworkUnmute, { once: true });
        // Try sound first; browsers that require a gesture can play silently.
        // A late gesture must never replay an ended or replaced clip.
        const current = () => emptyArtworkVideo === vid && vid.isConnected;
        const p = vid.play();
        if (p && p.catch) p.catch(() => {
          if (!current() || vid.ended) return;
          vid.muted = true;
          vid.play().catch(() => {});
          emptyArtworkUnmute = () => {
            clearArtworkUnmute();
            if (current() && !vid.ended) vid.muted = false;
          };
          document.addEventListener("pointerdown", emptyArtworkUnmute, true);
          document.addEventListener("keydown", emptyArtworkUnmute, true);
        });
        return;
      }
      screenEl.textContent = text;
    }

    async function toggleKeepAlive(paneId, want) {
      // CAS toggle: read current revision, POST; on a 409 conflict refetch + retry once.
      async function postWith(rev) {
        return fetch("/api/loop_engine/pane/" + encodeURIComponent(paneId), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ keep_alive: want, revision: rev }),
        });
      }
      try {
        const g = await fetch("/api/loop_engine", { cache: "no-store" });
        const cfg = g.ok ? await g.json() : {};
        let r = await postWith(cfg.revision || 0);
        if (r.status === 409) {
          const g2 = await fetch("/api/loop_engine", { cache: "no-store" });
          const cfg2 = g2.ok ? await g2.json() : {};
          r = await postWith(cfg2.revision || 0);
        }
      } catch (e) { /* transient — next poll reflects truth */ }
      refreshTerminals();
    }

    async function refreshTerminals() {
      try {
        const r = await fetch("/api/terminals", { cache: "no-store" });
        if (!r.ok) return;
        const data = await r.json();
        terminals = (data.terminals || []).filter((t) => t && t.pane_id);
        hasPanes = terminals.length > 0;   // drives the terminals-list adaptive cadence below
        if (hasPanes && emptyArtworkVideo) {
          screenEl.dataset.renderKey = "";
          renderPlainScreen("(loading transcript…)", false);
        }
        loopEngineEnabled = !!data.loop_engine_enabled;
        // keep selection if it still exists; else auto-focus the most relevant pane:
        //   1) one that NEEDS the operator (ASKING),
        //   2) else the pane whose status changed most recently — the one that just
        //      finished working / just transitioned (smallest since_s),
        //   3) else the first session.
        if (!selPaneId || !terminals.some((t) => t.pane_id === selPaneId)) {
          const act = pickDefaultPane(terminals);
          if (act) { selPaneId = act.pane_id; selAddr = act.addr; userScrolled = false; refreshScreen(); refreshPrompt(); }
          else { selPaneId = null; selAddr = null; }
        }
        renderList();
        renderViewHead();
        showComposer(!!selPaneId);
        if (attach) attach.syncDraft();
        const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
        set("h-terms", terminals.length);
        set("h-active", terminals.filter((t) => { const v = (t.visual_state || "").toLowerCase(); return v === "working" || v === "thinking"; }).length);
        const asking = terminals.filter((t) => (t.state || "").toUpperCase() === "ASKING").length;
        set("h-asking", asking);
        const aw = document.getElementById("h-asking-wrap");
        if (aw) aw.style.display = asking ? "" : "none";
        const hu = document.getElementById("h-updated");
        if (hu && data.generated_at) hu.textContent = "updated " + fmtLocalTime(data.generated_at);
      } catch (e) { /* keep last good list */ }
    }

    // The ONLY terminal view: the agent's own transcript (read-only, full conversation),
    // reflowed full-width. Internally this is the "history"/transcript path.
    async function refreshScreen() {
      if (!selPaneId || !screenEl) return;
      const wantPane = selPaneId; // pin the target: a slow response must never paint another pane
      try {
        const r = await fetch("/api/session_log/" + encodeURIComponent(selPaneId) +
          "?tail=4000&tools=" + (showTools ? "1" : "0"), { cache: "no-store" });
        if (!r.ok) return;
        const data = await r.json();
        if (selPaneId !== wantPane) return; // pane switched while in flight — drop the stale response
        let lines = data.lines || [];
        let source = data.source || "";
        // The .md lane's parallel "when said" stamps (absent on PTY-parse lanes → no chips).
        let turns = Array.isArray(data.turns) ? data.turns : null;
        let fromClientCache = false;
        const cacheKey = transcriptCacheKey(wantPane);
        if (isTranscriptSource(source) && lines.length) {
          lastTranscriptByPane.set(cacheKey, { lines: lines.slice(), source: source,
                                               turns: turns ? turns.slice() : null });
        } else if (source === "pending" && !lines.length) {
          const cached = lastTranscriptByPane.get(cacheKey);
          if (cached && cached.lines && cached.lines.length) {
            lines = cached.lines.slice();
            source = cached.source || "hermes";
            turns = cached.turns || null;
            fromClientCache = true;
          }
        }
        const isCapture = source === "capture" || source === "startup";
        // The "pending, no lines yet" branch is the ONLY empty-transcript state that
        // gets the placeholder artwork — a brand-new pane with nothing to show yet,
        // not "no transcript yet" (unresolvable log) or any state with real content.
        const isEmptyWaiting = !lines.length && source === "pending";
        const newText = lines.length
          ? lines.join("\n")
          : (isEmptyWaiting
              ? "(waiting for this agent's transcript — no conversation yet)"
              : "(no transcript yet — this pane has no resolvable agent log)");
        // Don't clobber the operator's text selection: if there's an active
        // (non-collapsed) selection inside the terminal, skip this refresh so a
        // copy/drag isn't wiped out mid-gesture. Picks back up once it collapses.
        const sel = window.getSelection && window.getSelection();
        const selectingHere = sel && !sel.isCollapsed && sel.rangeCount &&
          screenEl.contains(sel.anchorNode) && screenEl.contains(sel.focusNode);
        if (selectingHere) return;
        const renderKey = source + "\n" + newText + "\n" +
          (turns || []).map((t) => (t && t.i) + ":" + (t && t.ts) + ":" + (t && t.source) +
            ":" + (t && t.delivery && t.delivery.state) + ":" +
            (t && t.delivery && t.delivery.reason)).join("|");
        if (screenEl.dataset.renderKey !== renderKey) {
          screenEl.dataset.renderKey = renderKey;
          if (isTranscriptSource(source) && lines.length) renderTranscript(lines, source, turns);
          else renderPlainScreen(newText, isCapture, isEmptyWaiting);
          if (!userScrolled) screenEl.scrollTop = screenEl.scrollHeight;
        }
        if (refreshEl) {
          refreshEl.textContent = lines.length
            ? ((source === "pty" || source === "hermes" || source === "wavefront")
                ? source + " · " + lines.length + " lines" + (fromClientCache ? " cached" : "")
                : (data.source || "") + " · " + lines.length + " lines")
            : (source === "startup"
                ? (data.path ? "transcript pending flush" : "startup screen")
                : (source === "pending" ? "transcript pending" : "no transcript"));
        }
      } catch (e) { /* keep last good frame */ }
    }

    // When the selected pane is ASKING, show its menu options as buttons. Clicking one
    // moves the pane's ❯ selector with arrow keys (relative to the parsed current index)
    // and presses Enter — the documented interaction — through the gated send path.
    async function refreshPrompt() {
      const bar = document.getElementById("prompt-bar");
      const opts = document.getElementById("prompt-opts");
      if (!bar || !opts) return;
      // Follow the LIVE screen (parse the pane each tick), NOT the slower per-pane state
      // poll — so the bar reappears for EVERY question, including back-to-back ones right
      // after you answer (the cached state lags and would hide it).
      if (!selPaneId) { bar.style.display = "none"; return; }
      const forPane = selPaneId;   // the pane this question is parsed from
      try {
        const r = await fetch("/api/pane/" + encodeURIComponent(forPane) + "/prompt", { cache: "no-store" });
        if (forPane !== selPaneId) return;   // switched panes mid-fetch: a stale answer
        if (!r.ok) { bar.style.display = "none"; return; }
        const data = await r.json();
        if (forPane !== selPaneId) return;
        if (!data.asking || !(data.options || []).length) { bar.style.display = "none"; return; }
        const current = data.current || 0;
        const multi = !!data.multi;
        // Show the ACTUAL question from the live screen — it isn't in the transcript yet,
        // so this is the only place the operator can read "What art for Codex?" etc.
        const q = bar.querySelector(".prompt-q");
        if (q) q.textContent = data.question
          || (multi ? "pick any that apply, then Submit:" : "this agent is asking — pick an answer:");
        opts.textContent = "";
        data.options.forEach((o, idx) => {
          // Multi-select: clicking TOGGLES the checkbox (Space), bar stays open. Single-select:
          // clicking navigates + Enter (picks). Show the checkbox state on multi-select buttons.
          const box = multi ? (o.checked ? "☑ " : "☐ ") : "";
          const b = el("button",
                       "prompt-opt" + (o.selected ? " here" : "") + (multi && o.checked ? " checked" : ""),
                       box + o.n + ". " + (o.label || ""));
          b.title = multi ? "toggle this option (Space)" : "send: navigate to this option + Enter";
          b.addEventListener("click", () => answerPrompt(idx, current, data.options.length, multi, forPane));
          opts.appendChild(b);
        });
        // The confirm button only SUBMITS on multi-select (or when the form shows a Next/Submit
        // row); for single-select it stays the "confirm highlighted" bare-Enter it always was.
        const enterBtn = document.getElementById("prompt-enter");
        if (enterBtn) {
          enterBtn.textContent = multi ? "✓ Submit (send selected)" : "⏎ Enter (confirm highlighted)";
          enterBtn.classList.toggle("submit", multi);
        }
        bar.style.display = "";
      } catch (e) { /* keep last good */ }
    }

    async function answerPrompt(targetIdx, currentIdx, count, multi, forPane) {
      if (!selPaneId) return;
      if (forPane && forPane !== selPaneId) return;   // option belongs to another pane's question
      // Build a relative-navigation key sequence: move the selector to the option, then either
      // TOGGLE it (Space, multi-select — leaves the form open) or CONFIRM it (Enter, single-select).
      const delta = targetIdx - (currentIdx || 0);
      const keys = [];
      for (let i = 0; i < Math.abs(delta) && i < count; i++) keys.push(delta > 0 ? "down" : "up");
      keys.push(multi ? "space" : "enter");
      setCStatus(multi ? "toggling…" : "answering…", "busy");
      try {
        const r = await fetch("/api/pane/" + encodeURIComponent(selPaneId) + "/send", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pane_id: selPaneId, keys: keys, resume_work: !multi }),
        });
        const d = await r.json().catch(() => ({}));
        if (r.ok && d.ok) {
          const notice = sendNotice(d, multi ? "toggled ✓ — Submit when done" : "answered ✓");
          setCStatus(notice.msg, notice.cls);
          // Don't force-hide — re-poll the live screen a few times so the NEXT question
          // (multi-question forms / back-to-back asks) shows right away, or it hides if done.
          // For multi-select this also re-renders the buttons with the new checked state.
          setTimeout(refreshScreen, 300);
          [350, 800, 1500].forEach((ms) => setTimeout(refreshPrompt, ms));
        } else {
          setCStatus(d.error ? "refused: " + d.error : "answer failed", "bad");
        }
      } catch (e) { setCStatus("network error", "bad"); }
    }

    // `hints` (optional, from a composer module): {busy, done, interact} — the wording of the
    // in-flight and success status lines, and whether the send counts as an interaction.
    async function sendToPane(body, hints) {
      if (!selPaneId) return { ok: false, d: {} };
      const targetPane = selPaneId;
      hints = hints || {};
      setCStatus(hints.busy || "sending…", "busy");
      try {
        const r = await fetch("/api/pane/" + encodeURIComponent(targetPane) + "/send", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(Object.assign({ pane_id: targetPane }, body)),
        });
        const d = await r.json().catch(() => ({}));
        if (r.ok && d.ok) {
          // THE PANE THE OPERATOR ACTUALLY TYPES INTO. This is the live page's composer — the
          // single {text, enter:true} call commits the ledger event server-side, so its response
          // carries both the transcript refusal and the submit verification; it said "sent ✓"
          // unconditionally until item 3.
          const notice = sendNotice(d, hints.done || "sent ✓");
          setCStatus(notice.msg, notice.cls);
          // a real TEXT message (not a bare key press) = an interaction → float this pane to top
          if ((typeof body.text === "string" && body.text.trim()) || hints.interact) markInteract(targetPane);
          setTimeout(refreshScreen, 250);
          return { ok: true, d: d };
        }
        setCStatus(d.error ? "refused: " + d.error : "send failed", "bad");
        return { ok: false, d: d };
      } catch (e) { setCStatus("network error", "bad"); return { ok: false, d: {} }; }
    }

    // ---------------------------------------------------------- composer: screenshots in chat
    // Every chip / paste / drop / picker / upload / send-gate behaviour lives in
    // static/attach_composer.js (the browser half of the attachment_store unit). This page only
    // mounts it on the Live composer and hands it its own send + status line.
    attach = window.AttachComposer.mount({
      input: cInput,
      paneId: () => selPaneId,
      send: sendToPane,
      setStatus: setCStatus,
      rail: document.getElementById("attach-rail"),
      sendBtn: document.getElementById("composer-send"),
      attachBtn: document.getElementById("composer-attach"),
      fileInput: document.getElementById("composer-file"),
      dropTarget: composer,
      surface: "live",
    });
    Array.prototype.forEach.call(document.querySelectorAll(".btn.key"), (b) => {
      b.addEventListener("click", () => sendToPane({ key: b.getAttribute("data-key") }));
    });

    // (The Live-page big red STOP button was removed; use the Esc key button in the key-group
    //  to interrupt the agent. The Talk page's STOP and /api/pane/{addr}/stop are unaffected.)

    // ⏎ Enter / ✓ Submit in the answer pop-up. Single-select: a bare Enter confirms whatever
    // option the agent has highlighted. Multi-select: SUBMIT the toggled set — for the form
    // variant that shows a "Next/Submit" row we first navigate the ❯ down onto it, then Enter
    // (a bare Enter there would only toggle the focused option, never submit).
    const btnPromptEnter = document.getElementById("prompt-enter");
    if (btnPromptEnter) btnPromptEnter.addEventListener("click", async () => {
      if (!selPaneId) { setCStatus("select a terminal first", "bad"); return; }
      setCStatus("submitting…", "busy");
      // Re-read the live prompt so we know if there's a Submit row to land on first.
      let keys = ["enter"];
      try {
        const r = await fetch("/api/pane/" + encodeURIComponent(selPaneId) + "/prompt", { cache: "no-store" });
        const d = r.ok ? await r.json() : {};
        if (d && d.asking && d.submit) {
          const count = (d.options || []).length;
          const delta = count - (d.current || 0);   // submit row sits one past the last option
          keys = [];
          for (let i = 0; i < delta && i < count + 1; i++) keys.push("down");
          keys.push("enter");
        }
      } catch (e) { /* fall back to a bare Enter */ }
      sendToPane({ keys: keys });
      // let the live poll re-show the bar if another question follows
      setTimeout(refreshScreen, 300);
      [350, 800, 1500].forEach((ms) => setTimeout(refreshPrompt, ms));
    });

    // 📷 photo — drop the latest image's PATH from a chosen folder into the pane.
    //   single-click: newest image in the operator-selected folder (picked by
    //                 mtime — screenshots' date/time names line up with that).
    //   double-click: open the folder picker (choice saved in localStorage).
    const PHOTO_KEY = "obs.photoDir";
    const getPhotoDir = () => { try { return localStorage.getItem(PHOTO_KEY) || ""; } catch (e) { return ""; } };
    const setPhotoDir = (d) => { try { localStorage.setItem(PHOTO_KEY, d || ""); } catch (e) {} };
    const btnPhoto = document.getElementById("btn-photo");
    const photoPanel = document.getElementById("photo-panel");
    let photoClickTimer = null;
    let browseDir = "";   // dir currently shown in the picker

    async function sendLatestPhoto() {
      if (!selPaneId) { setCStatus("select a terminal first", "bad"); return; }
      setCStatus("finding latest photo…", "busy");
      try {
        const r = await fetch("/api/fs/list?dir=" + encodeURIComponent(getPhotoDir()), { cache: "no-store" });
        const d = await r.json();
        if (!d.ok) {
          // the saved folder is gone/not allowed — open the picker (it offers a way back)
          setCStatus((d.error || "folder error") + " — choose a photo folder", "bad");
          openPhotoPicker();
          return;
        }
        if (!d.latest) { setCStatus("no images in " + d.dir, "bad"); return; }
        // Put the RAW path into the COMPOSER INPUT (visible) — do NOT send to the pane
        // directly. The operator can see it, add a prompt, and press Send themselves.
        if (cInput) {
          const cur = cInput.value || "";
          cInput.value = (cur && !/\s$/.test(cur) ? cur + " " : cur) + d.latest.path + " ";
          cInput.focus();
        }
        setCStatus("added " + d.latest.name + " — review & Send", "ok");
      } catch (e) { setCStatus("network error", "bad"); }
    }

    async function renderPhotoPicker(dir) {
      if (!photoPanel) return;
      try {
        const r = await fetch("/api/fs/list?dir=" + encodeURIComponent(dir || ""), { cache: "no-store" });
        const d = await r.json();
        if (!d.ok) {
          // A saved folder that no longer resolves used to dead-end here: the error went into a
          // panel that was never un-hidden, with no navigation. Show it, and offer the default.
          photoPanel.textContent = "";
          photoPanel.appendChild(el("div", "ph-err", (d.error || "cannot read folder") + (dir ? ": " + dir : "")));
          if (dir) {   // the default ("") cannot loop back here
            const reset = el("button", "ph-dir", "⟲ browse from the default folder");
            reset.addEventListener("click", () => renderPhotoPicker(""));
            photoPanel.appendChild(reset);
          }
          photoPanel.hidden = false;
          return;
        }
        browseDir = d.dir;
        photoPanel.textContent = "";
        photoPanel.appendChild(el("div", "ph-path", d.dir));
        const nav = el("div", "ph-nav");
        if (d.parent) {
          const up = el("button", "ph-dir", "⬆ ..");
          up.addEventListener("click", () => renderPhotoPicker(d.parent));
          nav.appendChild(up);
        }
        (d.dirs || []).forEach((sub) => {
          const b = el("button", "ph-dir", "📁 " + sub.name);
          b.addEventListener("click", () => renderPhotoPicker(sub.path));
          nav.appendChild(b);
        });
        photoPanel.appendChild(nav);
        // latest-photo preview
        const prev = el("div", "ph-prev");
        if (d.latest) {
          const img = document.createElement("img");
          img.className = "ph-img"; img.src = "/api/fs/image?path=" + encodeURIComponent(d.latest.path);
          prev.appendChild(img);
          prev.appendChild(el("div", "ph-name", "latest: " + d.latest.name));
        } else {
          prev.appendChild(el("div", "ph-name", "no images here"));
        }
        photoPanel.appendChild(prev);
        const use = el("button", "ph-use", "✓ Use this folder");
        use.addEventListener("click", () => {
          setPhotoDir(browseDir);
          photoPanel.hidden = true;
          setCStatus("photo folder: " + browseDir, "ok");
        });
        photoPanel.appendChild(use);
        photoPanel.hidden = false;
      } catch (e) { /* leave as-is */ }
    }
    function openPhotoPicker() { renderPhotoPicker(getPhotoDir()); }

    if (btnPhoto) {
      btnPhoto.addEventListener("click", () => {
        if (photoClickTimer) return;                 // second click of a dbl -> ignore here
        photoClickTimer = setTimeout(() => {
          photoClickTimer = null;
          if (!getPhotoDir()) openPhotoPicker();     // first time: choose the folder
          else sendLatestPhoto();
        }, 220);
      });
      btnPhoto.addEventListener("dblclick", () => {
        if (photoClickTimer) { clearTimeout(photoClickTimer); photoClickTimer = null; }
        openPhotoPicker();
      });
      document.addEventListener("click", (e) => {
        if (photoPanel && !photoPanel.hidden && !photoPanel.contains(e.target) && e.target !== btnPhoto)
          photoPanel.hidden = true;
      });
    }

    // /exit — send the literal slash-command + Enter to the focused CLI (just a send).
    const btnExit = document.getElementById("btn-exit");
    if (btnExit) btnExit.addEventListener("click", () => {
      if (!selPaneId) { setCStatus("select a terminal first", "bad"); return; }
      // ONE call, {text, enter:true}: the server types /exit, settles 0.35 s (which covers the
      // slash-command autocomplete the old 250 ms client timeout waited for), then presses
      // Enter — same fix as the composer, so a client-side hiccup can no longer strand the
      // literal "/exit" in the input box (run 2026-08-16_0001).
      setCStatus("sending /exit…", "busy");
      sendToPane({ text: "/exit", enter: true });   // its own notice reports sent/refused/NOT SUBMITTED
    });

    // generic pane-resize action button → POST /api/pane/{id}/resize, then refresh the view
    // ✕ close — DESTRUCTIVE; confirm first, then re-list (selection auto-moves).
    const btnClose = document.getElementById("btn-close");
    if (btnClose) btnClose.addEventListener("click", () => {
      if (!selPaneId) { setCStatus("select a terminal first", "bad"); return; }
      const what = selAddr || selPaneId;
      if (!window.confirm("Close (kill) pane " + what +
                          " ?\nThis terminates whatever is running in it.")) return;
      closePane();
    });

    async function closePane() {
      if (!selPaneId) return;
      setCStatus("closing…", "busy");
      try {
        const r = await fetch("/api/pane/" + encodeURIComponent(selPaneId) + "/close", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pane_id: selPaneId }),
        });
        const d = await r.json().catch(() => ({}));
        if (r.ok && d.ok) {
          setCStatus("closed ✓", "ok");
          selPaneId = null; selAddr = null;     // force re-pick on the next list refresh
          refreshTerminals();
        } else {
          setCStatus(d.error ? "failed: " + d.error : "close failed", "bad");
        }
      } catch (e) { setCStatus("network error", "bad"); }
    }

    if (screenEl) {
      screenEl.addEventListener("scroll", () => {
        // if the operator scrolls away from the bottom, pause auto-scroll until reselect/refresh near bottom
        const nearBottom = screenEl.scrollHeight - screenEl.scrollTop - screenEl.clientHeight < 40;
        userScrolled = !nearBottom;
      });
    }

    // ---- Recent chat-history panel (left column, above the pane list) -------------
    // Browse the durable per-chat files written under pane_logs/chat_history/. P2 = browse +
    // hide + count (5/10/15/20); P3 = inject a selected chat into the SELECTED pane (full paste
    // or a Local-LLM-compacted briefing). Delete (P4) hangs off the same row markup later.
    // Self-contained + guarded: a page without #chat-history-panel just skips all of this.
    const histPanel = document.getElementById("chat-history-panel");
    const histListEl = document.getElementById("ch-list");
    const histCountEl = document.getElementById("ch-count");
    const histCollapseEl = document.getElementById("ch-collapse");
    const histConsumerEl = document.getElementById("ch-consumer");
    const histActions = document.getElementById("ch-actions");
    const histInjectFull = document.getElementById("ch-inject-full");
    const histInjectCompact = document.getElementById("ch-inject-compact");
    const histInjectCompacted = document.getElementById("ch-inject-compacted");
    const histInjectStatus = document.getElementById("ch-inject-status");
    let histChats = [];
    let selHistId = null;
    let labReady = false;      // is a Local LLM loaded on /lab? (gates the Compact button)
    // pane_id -> consumer row (overflow / behind / error streak). Empty when healthy.
    let consumerByPane = Object.create(null);
    let consumerTop = null;    // last /api/chat_history/consumer_state payload (for the head chip)
    let histLimit = (function () {
      try { const v = parseInt(localStorage.getItem("obs.ch.limit"), 10);
            return [5, 10, 15, 20].indexOf(v) >= 0 ? v : 5; } catch (e) { return 5; }
    })();
    let histCollapsed = (function () { try { return localStorage.getItem("obs.ch.collapsed") === "1"; } catch (e) { return false; } })();

    const KNOWN_AGENTS = AGENT_KINDS;        // module-scope: the ONE agent-kind list
    function relTime(iso) {
      const t = Date.parse(iso || "");
      if (!isFinite(t)) return "";
      let s = Math.max(0, Math.floor((Date.now() - t) / 1000));
      if (s < 60) return s + "s ago";
      if (s < 3600) return Math.floor(s / 60) + "m ago";
      if (s < 86400) return Math.floor(s / 3600) + "h ago";
      return Math.floor(s / 86400) + "d ago";
    }
    function cwdTail(p) {
      const parts = String(p || "").split("/").filter(Boolean);
      return parts.length ? "…/" + parts[parts.length - 1] : "";
    }

    // Per-row ✕ delete (top-right). The two-step ARM lives in the shared makeArmedDeleteBtn;
    // this supplies the chat's own delete call. DISABLED on a live pane's row — close the pane
    // first (the locked decision).
    function makeDeleteBtn(c) {
      return makeArmedDeleteBtn({
        disabled: !!c.live,
        disabledTitle: "pane is live — close it first",
        title: "delete this history",
        onError: (msg) => setInjectStatus(msg, "err"),
        onDelete: async () => {
          const r = await fetch("/api/chat_history/" + encodeURIComponent(c.chat_id), { method: "DELETE" });
          const d = await r.json().catch(() => ({}));
          if (!(r.ok && d.ok)) throw new Error(d.error || ("delete failed (" + r.status + ")"));
          if (selHistId === c.chat_id) selHistId = null;
          refreshHistory();
        },
      });
    }

    // Per-row ✎ rename. Clicking turns the title line into an inline input; Enter / blur saves via
    // PATCH (empty clears the name → falls back to preview), Esc cancels. Non-destructive — renames
    // the LABEL only, so it works for a live or closed chat. (saveChatName is module-scope: the
    // Closed Sessions rows PATCH the very same endpoint.)
    function beginRename(c, row) {
      if (!row || row.querySelector(".ch-name-edit")) return;   // already editing
      beginInlineRename({
        titleEl: row.querySelector(".ch-title"),
        value: c.name,
        refresh: refreshHistory,
        onError: (msg) => setInjectStatus(msg, "err"),
        save: async (value) => {
          c.name = await saveChatName(c.chat_id, value);         // optimistic local update
        },
      });
    }
    function makeRenameBtn(c) {
      return makeRenameBtnFor("rename this chat",
        (btn) => beginRename(c, btn.closest(".ch-row")));
    }

    // Compact label for a consumer flag (overflow / stalled cursor / error streak).
    function consumerFlagLabel(p) {
      if (!p) return "";
      const bits = [];
      if ((p.overflow_depth || 0) > 0) bits.push("q" + p.overflow_depth);
      if (p.cursor_behind) bits.push("behind");
      if ((p.error_streak || 0) > 0) bits.push("err×" + p.error_streak);
      return bits.join(" · ") || "flag";
    }
    function consumerFlagTitle(p) {
      if (!p) return "";
      const lines = [];
      if ((p.overflow_depth || 0) > 0)
        lines.push("overflow queue: " + p.overflow_depth + " turn(s) not yet in the transcript");
      if (p.cursor_behind)
        lines.push("cursor " + p.cursor + " behind ledger head " + p.ledger_head_seq);
      if ((p.error_streak || 0) > 0)
        lines.push("error streak " + p.error_streak + (p.last_error ? (": " + p.last_error) : ""));
      if ((p.gap_count || 0) > 0)
        lines.push("gaps: " + p.gap_count + " (" + (p.gap_lost || 0) + " lost)");
      if ((p.quarantine_depth || 0) > 0)
        lines.push("quarantine: " + p.quarantine_depth);
      if (p.conditions && p.conditions.length)
        lines.push("conditions: " + p.conditions.join(", "));
      return lines.join("\n") || "ledger consumer attention";
    }
    function renderConsumerHead() {
      if (!histConsumerEl) return;
      const data = consumerTop;
      if (!data) { histConsumerEl.hidden = true; return; }
      histConsumerEl.className = "ch-consumer";
      if (data.condition === "ptyd_unreachable" || data.condition === "pane_list_failed"
          || data.condition === "report_failed") {
        histConsumerEl.hidden = false;
        histConsumerEl.classList.add("down");
        histConsumerEl.textContent = data.condition === "ptyd_unreachable" ? "ptyd ↓" : "consumer ?";
        histConsumerEl.title = data.condition + (data.error ? (": " + data.error) : "");
        return;
      }
      const t = data.totals || {};
      const flagged = t.flagged || 0;
      if (!flagged) { histConsumerEl.hidden = true; return; }
      histConsumerEl.hidden = false;
      const bad = (t.error_streaks || 0) > 0;
      histConsumerEl.classList.add(bad ? "bad" : "warn");
      const bits = [];
      if (t.behind) bits.push(t.behind + " behind");
      if (t.overflow_depth) bits.push("q" + t.overflow_depth);
      if (t.error_streaks) bits.push(t.error_streaks + " err");
      histConsumerEl.textContent = flagged + " · " + bits.join(" · ");
      histConsumerEl.title = flagged + " pane(s) need attention (overflow / stalled cursor / error)";
    }

    function renderHistory() {
      if (!histListEl) return;
      // Don't clobber an in-progress rename: if a name input is open, skip this (poll-driven)
      // re-render. The edit's own commit/cancel calls refreshHistory() when it's done.
      if (histListEl.querySelector(".ch-name-edit")) return;
      histListEl.textContent = "";
      renderConsumerHead();
      if (!histChats.length) {
        histListEl.appendChild(el("div", "ch-empty", "no chats yet"));
        return;
      }
      histChats.forEach((c) => {
        const row = el("div", "ch-row");
        row.dataset.chat = c.chat_id;
        if (c.chat_id === selHistId) row.classList.add("sel");
        const cflag = c.pane_id ? consumerByPane[String(c.pane_id)] : null;

        const top = el("div", "ch-top");
        const rt = String(c.runtime || "").toLowerCase();
        const badge = el("span", "ch-badge" + (KNOWN_AGENTS.indexOf(rt) >= 0 ? "" : " other"), rt || "shell");
        if (KNOWN_AGENTS.indexOf(rt) >= 0) badge.dataset.agent = rt;
        top.appendChild(badge);
        if (c.live) {
          const lv = el("span", "ch-live");
          lv.appendChild(el("span", "ch-live-dot"));
          lv.appendChild(document.createTextNode("live"));
          top.appendChild(lv);
        }
        if (cflag && cflag.flagged) {
          const isBad = (cflag.error_streak || 0) > 0;
          row.classList.add("flagged");
          if (isBad) row.classList.add("bad");
          const fl = el("span", "ch-flag" + (isBad ? " bad" : ""), consumerFlagLabel(cflag));
          fl.title = consumerFlagTitle(cflag);
          top.appendChild(fl);
        }
        top.appendChild(el("span", "ch-when", relTime(c.created_at)));
        top.appendChild(makeRenameBtn(c));    // ✎ rename (top-right)
        top.appendChild(makeDeleteBtn(c));    // ✕ delete (top-right; disabled while pane live)
        row.appendChild(top);

        // Title line: the operator NAME if set (bold), else the first-message preview.
        const hasName = !!(c.name && c.name.trim());
        const title = el("div", "ch-title" + (hasName ? " named" : ""),
                         hasName ? c.name : (c.preview || "(no messages)"));
        title.dataset.chat = c.chat_id;
        row.appendChild(title);
        // When a name is set, keep the preview as a dimmer subtitle so context isn't lost.
        if (hasName && c.preview) row.appendChild(el("div", "ch-preview sub", c.preview));

        const meta = [];
        // A LARGE chat's row count comes from a bounded HEAD read (store._META_READ_CAP), which is
        // what stops a runaway file OOM'ing this panel — so for those it is a floor, not a count,
        // and printing it bare states a number that is simply wrong. The store already flags it;
        // the row just never said so. Visible now because a chat that ROLLS is by definition an
        // oversized one, and its closed segment is the row an operator goes looking for.
        if (c.turns != null) meta.push(c.turns + (c.truncated ? "+" : "") +
                                       (c.turns === 1 && !c.truncated ? " turn" : " turns"));
        const ct = cwdTail(c.cwd);
        if (ct) meta.push(ct);
        // ROLLOVER SEGMENTS (chat_history item 10). A chat that reached the 8 MiB append cap rolls
        // to a fresh file, so one conversation can be a CHAIN. Say so on the row: without it a
        // rolled segment reads as a talk that began mid-sentence, and the earlier half looks like
        // an unrelated chat that happens to sit above it. The stitched single-transcript view is a
        // follow-up; the link is what stops the split being invisible.
        if (c.rolled_from) meta.push("continues an earlier segment");
        if (c.rolled_to) meta.push("continued in a later segment");
        row.appendChild(el("div", "ch-meta", meta.join(" · ")));

        row.addEventListener("click", () => {
          selHistId = (selHistId === c.chat_id) ? null : c.chat_id;
          histListEl.querySelectorAll(".ch-row").forEach((r) =>
            r.classList.toggle("sel", r.dataset.chat === selHistId));
          setInjectStatus("");
          updateInjectButtons();
        });
        histListEl.appendChild(row);
      });
      updateInjectButtons();
    }

    async function refreshHistory() {
      if (!histPanel) return;
      try {
        const r = await fetch("/api/chat_history?limit=" + encodeURIComponent(histLimit), { cache: "no-store" });
        if (!r.ok) return;
        const data = await r.json();
        histChats = (data && data.chats) || [];
        if (selHistId && !histChats.some((c) => c.chat_id === selHistId)) selHistId = null;
        renderHistory();
      } catch (e) { /* leave the last render up on a transient error */ }
    }

    async function refreshConsumerState() {
      if (!histPanel) return;
      try {
        const r = await fetch("/api/chat_history/consumer_state", { cache: "no-store" });
        if (!r.ok) return;
        const data = await r.json();
        consumerTop = data || null;
        const next = Object.create(null);
        ((data && data.panes) || []).forEach((p) => {
          if (p && p.pane_id && p.flagged) next[String(p.pane_id)] = p;
        });
        consumerByPane = next;
        // Re-render only when History is idle (no open rename) so the chip/flags update.
        if (histListEl && !histListEl.querySelector(".ch-name-edit")) renderHistory();
        else renderConsumerHead();
      } catch (e) { /* keep last known surface on a transient error */ }
    }

    function setInjectStatus(msg, cls) {
      if (!histInjectStatus) return;
      histInjectStatus.textContent = msg || "";
      histInjectStatus.className = "ch-inject-status" + (cls ? " " + cls : "");
    }

    // Reflect the current selection on the inject controls: the bar shows only when a chat row is
    // selected; Inject needs a target pane too; Compact additionally needs a Local LLM loaded.
    function updateInjectButtons() {
      if (!histActions) return;
      const haveChat = !!selHistId;
      histActions.hidden = !haveChat;
      const havePane = !!selPaneId;
      if (histInjectFull) {
        histInjectFull.disabled = !(haveChat && havePane);
        histInjectFull.title = !havePane
          ? "select a live pane first (click a terminal on the left)"
          : "paste the whole conversation into the selected pane";
      }
      if (histInjectCompact) {
        histInjectCompact.disabled = !(haveChat && havePane && labReady);
        histInjectCompact.title = !havePane
          ? "select a live pane first (click a terminal on the left)"
          : !labReady ? "start a Local LLM on the LAB page to enable compaction"
          : "compact via the Local LLM (saves a _compacted file), then paste into the selected pane";
      }
      // "Inject compacted" only EXISTS when the selected chat has a saved _compacted sidecar.
      if (histInjectCompacted) {
        const sel = haveChat ? histChats.find((c) => c.chat_id === selHistId) : null;
        const hasCompacted = !!(sel && sel.has_compacted);
        histInjectCompacted.hidden = !hasCompacted;
        histInjectCompacted.disabled = !(hasCompacted && havePane);
        histInjectCompacted.title = !havePane
          ? "select a live pane first (click a terminal on the left)"
          : "paste the saved compacted summary (no Local LLM needed)";
      }
    }

    async function doInject(mode) {
      if (!selHistId) { setInjectStatus("select a chat first", "err"); return; }
      if (!selPaneId) { setInjectStatus("select a live pane first", "err"); return; }
      setInjectStatus(mode === "compact" ? "compacting…" : "injecting…", "busy");
      if (histInjectFull) histInjectFull.disabled = true;
      if (histInjectCompact) histInjectCompact.disabled = true;
      if (histInjectCompacted) histInjectCompacted.disabled = true;
      try {
        const r = await fetch("/api/chat_history/" + encodeURIComponent(selHistId) + "/inject", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pane_id: selPaneId, mode: mode }),
        });
        const d = await r.json().catch(() => ({}));
        if (r.ok && d.ok) {
          setInjectStatus("pasted " + (d.chars || 0) + " chars → review & press Enter", "ok");
          markInteract(selPaneId);           // injecting into a pane = interacting → float it to top
          setTimeout(refreshScreen, 300);   // show the pasted text under the selected pane
          // a fresh Compact wrote a _compacted sidecar → refresh so "Inject compacted" appears
          if (mode === "compact") refreshHistory();
        } else {
          setInjectStatus(d.error || ("inject failed (" + r.status + ")"), "err");
        }
      } catch (e) {
        setInjectStatus("network error", "err");
      } finally {
        updateInjectButtons();
      }
    }

    async function refreshLabReady() {
      if (!histPanel) return;
      try {
        const r = await fetch("/api/lab/ping", { cache: "no-store" });
        const d = r.ok ? await r.json() : {};
        labReady = !!(d && d.ready);
      } catch (e) { /* keep last known state */ }
      updateInjectButtons();
    }

    (function initHistoryPanel() {
      if (!histPanel) return;
      histPanel.hidden = false;
      histPanel.classList.toggle("collapsed", histCollapsed);
      if (histCollapseEl) histCollapseEl.setAttribute("aria-expanded", String(!histCollapsed));
      if (histCountEl) {
        histCountEl.value = String(histLimit);
        histCountEl.addEventListener("change", () => {
          const v = parseInt(histCountEl.value, 10);
          histLimit = [5, 10, 15, 20].indexOf(v) >= 0 ? v : 5;
          try { localStorage.setItem("obs.ch.limit", String(histLimit)); } catch (e) {}
          refreshHistory();
        });
      }
      if (histCollapseEl) {
        histCollapseEl.addEventListener("click", () => {
          histCollapsed = !histCollapsed;
          histPanel.classList.toggle("collapsed", histCollapsed);
          histCollapseEl.setAttribute("aria-expanded", String(!histCollapsed));
          try { localStorage.setItem("obs.ch.collapsed", histCollapsed ? "1" : "0"); } catch (e) {}
        });
      }
      if (histInjectFull) histInjectFull.addEventListener("click", () => doInject("full"));
      if (histInjectCompact) histInjectCompact.addEventListener("click", () => doInject("compact"));
      if (histInjectCompacted) histInjectCompacted.addEventListener("click", () => doInject("compacted"));
      updateInjectButtons();
    })();

    // new-terminal spawn buttons (reused from the board)
    wireNewTerminalButtons(refreshTerminals);

    // transcript filter: Conversation (tools hidden) vs All — persisted in localStorage
    (function () {
      const f = document.getElementById("tx-filter");
      if (!f) return;
      const sync = () => f.querySelectorAll(".seg").forEach((b) =>
        b.classList.toggle("on", (b.getAttribute("data-tx") === "all") === showTools));
      sync();
      f.querySelectorAll(".seg").forEach((b) => b.addEventListener("click", () => {
        showTools = (b.getAttribute("data-tx") === "all");
        try { localStorage.setItem("obs.txtools", showTools ? "1" : "0"); } catch (e) {}
        sync();
        refreshScreen();
      }));
    })();

    // ---- adaptive poll cadence (idle-CPU nro 2) --------------------------
    // The per-function cadences below are UNCHANGED from before this card — a visible tab with
    // at least one pane stays exactly as responsive. Two throttles layer on top:
    //   * tab hidden -> every one of these backs off to a shared heartbeat (nobody is watching);
    //   * tab visible but ZERO panes -> only the terminals-list poll itself backs off further
    //     (nothing to be responsive TO); the per-pane refreshes (refreshScreen/refreshPrompt/
    //     refreshChanges) already no-op without a fetch when nothing is selected, so they stay
    //     on their normal cadence — there is nothing extra to save there.
    // Becoming visible again fires an IMMEDIATE refresh on every one of these (the view must be
    // current the instant you look), then reschedules from its own cadence rule.
    const HIDDEN_MS = 30000;          // tab hidden — one shared heartbeat for everything
    const IDLE_TERMINALS_MS = 12000;  // visible, but zero panes — the terminals-list poll only
    let hasPanes = false;             // updated by refreshTerminals() below

    // AWAITED (capacity card 2): each timer waits for its own call to finish before it schedules
    // the next one, so a slow server never gets a second copy of the same poll from this tab while
    // the first is still in flight. fireNow() during an in-flight call runs once more right after
    // it (the view must be current the instant you look), never beside it.
    function adaptiveTimer(fn, delayFn) {
      let handle = null;
      let running = false;
      let again = false;
      async function tick() {
        if (handle) { clearTimeout(handle); handle = null; }
        if (running) { again = true; return; }
        running = true;
        try { await fn(); } catch (e) { /* each poll keeps its last good view */ }
        running = false;
        if (again) { again = false; tick(); return; }
        handle = setTimeout(tick, delayFn());
      }
      return {
        fn,
        start() {
          if (handle) clearTimeout(handle);
          handle = null;
          if (!running) handle = setTimeout(tick, delayFn());   // in flight: it re-arms itself
        },
        fireNow() { tick(); },
      };
    }

    const pollTimers = [
      adaptiveTimer(refreshTerminals, () => document.hidden ? HIDDEN_MS : (hasPanes ? 3000 : IDLE_TERMINALS_MS)),
      adaptiveTimer(refreshScreen,    () => document.hidden ? HIDDEN_MS : 1600),
      adaptiveTimer(refreshPrompt,    () => document.hidden ? HIDDEN_MS : 1600),
      adaptiveTimer(refreshChanges,   () => document.hidden ? HIDDEN_MS : 4000),
      adaptiveTimer(refreshHistory,   () => document.hidden ? HIDDEN_MS : 5000),
      adaptiveTimer(refreshConsumerState, () => document.hidden ? HIDDEN_MS : 5000),
      adaptiveTimer(refreshLabReady,  () => document.hidden ? HIDDEN_MS : 6000),
    ];
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) pollTimers.forEach((t) => t.fireNow());
      else pollTimers.forEach((t) => t.start());   // just re-arm at the heartbeat cadence
    });

    // initial paint + polling cadences. The four first paints run AS each timer's first call
    // (fireNow), so a slow first answer is never overlapped by the same timer's next poll (audit,
    // rework #1); the per-pane refreshes start on their normal cadence, as before.
    const initialPaint = new Set([refreshTerminals, refreshHistory, refreshConsumerState,
                                  refreshLabReady]);
    pollTimers.forEach((t) => (initialPaint.has(t.fn) ? t.fireNow() : t.start()));
  }

  // Shared: wire the "+ claude / + codex" spawn buttons (POST /api/terminal/new).
  function wireNewTerminalButtons(after, statusSetter) {
    const termStatus = document.getElementById("term-status");
    function setTermStatus(msg, cls) {
      // A page without #term-status passes its own status line, so a spawn's
      // progress and failure are visible there (TALK-05: they used to vanish silently).
      if (statusSetter) { statusSetter(msg, cls); return; }
      if (!termStatus) return;
      termStatus.textContent = msg || "";
      termStatus.className = "composer-status" + (cls ? " " + cls : "");
    }
    Array.prototype.forEach.call(document.querySelectorAll(".btn.new-term"), function (b) {
      // Mouse-only: a focused button is activated by Enter/Space (which the user hits to
      // confirm the agent's TUI prompt), which was re-firing this and spawning extras.
      b.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") ev.preventDefault();
      });
      b.addEventListener("click", async function (ev) {
        if (ev && ev.detail === 0) return;   // keyboard-synthesized click -> ignore
        b.blur();                            // drop focus so the next Enter goes elsewhere
        const agent = b.getAttribute("data-agent");
        setTermStatus("opening " + agent + "…", "busy");
        b.disabled = true;
        try {
          const r = await fetch("/api/terminal/new", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ agent: agent }),
          });
          const d = await r.json().catch(function () { return {}; });
          if (r.ok && d.ok) {
            const opened = "opened " + agent + (d.output ? " (" + d.output + ")" : "");
            // A watcher-budget warning is diagnostic, never a refused spawn. Keep the successful
            // pane identity visible and put the one server-authored warning beside it.
            setTermStatus(d.warning ? opened + " — " + d.warning : opened,
                          d.warning ? "warn" : "ok");
            // Hand the spawned pane_id to the callback so a caller can auto-select
            // the pane it just spawned. Extra arg is harmless to callbacks that ignore it.
            if (after) setTimeout(function () { after(d.pane_id); }, 1200);
          } else {
            setTermStatus(d.error ? "failed: " + d.error : "spawn failed", "bad");
          }
        } catch (e) {
          setTermStatus("network error", "bad");
        } finally {
          b.disabled = false;
        }
      });
    });
  }


  // Schema-v2 Gallery: bot targets remain fixed at left; every reusable media set
  // and all seven immutable status slots live in the scrolling library at right.
  function startGallery(opts) {
    wireRestartButtons();
    opts = opts || {};
    const deck = document.getElementById("holo-deck");
    if (!deck) return;
    const SET_MIME = "application/x-observatory-media-set";
    const SLOT_MIME = "application/x-observatory-media-slot";
    const INBOX_MIME = "application/x-observatory-inbox-item";
    const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)");
    const motionReduced = () => !!(reduced && reduced.matches);
    let state = {
      statuses: [],
      sets: {},
      bot_targets: {},
      saved_bot_targets: {},
      inbox: [],
    };
    // Terminal bindings state (YAML-backed, separate from manifest)
    const KNOWN_RUNTIMES = ["claude", "codex", "opencode", "qwen", "grok", "hermes", "antigravity", "wavefront", "kimi"];
    let bindingsState = { revision: 0, bindings: {}, runtime_map: {}, terminals: [], stale: [] };
    let pendingBindings = {}; // browser-staged, not yet saved
    let bindingsDirty = false; // true when pendingBindings differs from saved
    let addTargetFormOpen = false;
    let activeSetFilter = "all"; // "all" or a set_id — the toolbar quick-nav filter
    let helpOpen = false;        // Media Inbox "? Info" panel

    async function request(method, url, body) {
      const response = await fetch(url, {
        method: method,
        headers: body ? { "Content-Type": "application/json" } : undefined,
        body: body ? JSON.stringify(body) : undefined,
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.error || ("request failed " + response.status));
      return data;
    }
    // The status line is rebuilt by every render(); remember the last message and re-apply it
    // there, or a "saved…" set just before a refresh() vanished the instant it appeared.
    let lastNotice = { message: "", bad: false };
    function notice(message, bad) {
      lastNotice = { message: message || "", bad: !!bad };
      const node = document.getElementById("gal-v2-status");
      if (node) {
        node.textContent = message || "";
        node.title = message || "";                 // full text stays reachable when ellipsized
        node.className = "gal-v2-status" + (bad ? " bad" : "");
      }
    }
    // A failed load must be VISIBLE (GAL-06): never draw an error body as an empty, editable
    // gallery, and never leave the 'powering up' placeholder forever.
    let rendered = false;
    function showLoadError(message) {
      if (rendered) { notice("could not reload the gallery: " + message, true); return; }
      deck.textContent = "";
      const box = el("div", "gal-v2-load-error");
      box.appendChild(el("strong", null, "The gallery could not load."));
      box.appendChild(el("div", null, message));
      const retry = el("button", "btn", "Retry");
      retry.addEventListener("click", () => refresh());
      box.appendChild(retry);
      deck.appendChild(box);
    }
    async function refresh() {
      let response, data = null;
      try {
        response = await fetch("/api/gallery/state", { cache: "no-store" });
        data = await response.json().catch(() => null);
      } catch (error) { showLoadError(String(error)); return; }
      if (!response.ok || !data || data.ok === false) {
        showLoadError((data && (data.error || data.detail)) || ("HTTP " + response.status));
        return;                                     // keep the last good state (and its revision)
      }
      state = data;
      render();
      rendered = true;
    }
    async function refreshBindings() {
      try {
        const r = await fetch("/api/gallery/bindings", { cache: "no-store" });
        const d = await r.json();
        if (!d.ok) return;
        bindingsState = d;
        // Only reset pendingBindings from server when NOT dirty.
        // When dirty, we keep pending state untouched (including explicit "" clears).
        if (!bindingsDirty) {
          pendingBindings = Object.assign({}, d.bindings);
        }
        // Gently refresh terminal selectors: rebuild options but preserve pending value.
        document.querySelectorAll(".target-terminal-select").forEach((sel) => {
          const targetId = sel.dataset.targetId;
          if (!targetId) return;
          buildTerminalOptions(sel, targetId);
        });
        updateBindingButtons();
        // Update runtime chip checked state in-place without a full re-render.
        document.querySelectorAll(".target-card[data-target-id]").forEach((card) => {
          const targetId = card.dataset.targetId;
          card.querySelectorAll(".runtime-chip").forEach((chip) => {
            const runtime = chip.dataset.runtime;
            if (!runtime) return;
            const isChecked = (d.runtime_map || {})[runtime] === targetId;
            chip.className = "runtime-chip" + (isChecked ? " checked" : "");
            chip.textContent = (isChecked ? "✓ " : "") + runtime;
          });
        });
      } catch (e) { /* silent — terminal polling errors must not disrupt the gallery */ }
    }
    function setById(setId) { return state.sets && state.sets[setId]; }
    function resolvedPhoto(mediaSet, status) {
      const slot = mediaSet && mediaSet.slots && mediaSet.slots[status];
      return slot && slot.resolved_photo_url;
    }
    function completeness(mediaSet) {
      let originals = 0, fallbacks = 0;
      state.statuses.forEach((status) => {
        const slot = mediaSet.slots[status];
        if (slot.photo) originals++;
        if (slot.video) originals++;
        if (!slot.photo && slot.resolved_fallback_from) fallbacks++;   // what the card actually shows
      });
      return originals + "/14 original assets, " + fallbacks + " fallback" + (fallbacks === 1 ? "" : "s");
    }
    // Which bot targets currently use this set — shown as pills on the set header.
    function assignedTargetsForSet(setId) {
      const list = [];
      Object.keys(state.bot_targets || {}).forEach((tid) => {
        const t = state.bot_targets[tid];
        if (t && t.set_id === setId) list.push({ id: tid, label: t.label });
      });
      return list;
    }
    function mediaPreview(kind, slot, label) {
      const asset = slot[kind];
      const photo = slot.resolved_photo_url || "";
      let statusText = "Missing";
      let statusCls = "missing";
      if (kind === "photo" && asset) { statusText = "Original"; statusCls = "ok-orig"; }
      if (kind === "photo" && !asset && slot.resolved_fallback_from) {
        statusText = "Fallback from " + slot.resolved_fallback_from; statusCls = "warn";
      }
      if (kind === "video" && asset) { statusText = "Ready"; statusCls = "ok-video"; }
      const card = el("div", "media-card kind-" + kind + (statusText === "Missing" ? " is-missing" : ""));
      card.tabIndex = 0;
      const preview = el("div", "media-preview");
      // Corner kind pill: PHOTO vs ▶ VIDEO, so the two stacked rows read as distinct kinds.
      preview.appendChild(el("span", "media-kind-badge", kind === "photo" ? "PHOTO" : "▶ VIDEO"));
      if (kind === "photo") {
        const image = document.createElement("img");
        image.alt = label + " photo";
        if (photo) image.src = photo;
        preview.appendChild(image);
      } else {
        const image = document.createElement("img");
        image.alt = label + " poster";
        if (photo) image.src = photo;
        preview.appendChild(image);
        if (asset && asset.url && !motionReduced()) {
          const video = document.createElement("video");
          video.muted = true; video.loop = true; video.playsInline = true; video.preload = "metadata";
          video.poster = photo; video.src = asset.url; video.style.display = "none";
          const play = () => { video.style.display = "block"; const p = video.play(); if (p && p.catch) p.catch(() => { video.style.display = "none"; }); };
          const stop = () => { try { video.pause(); } catch (e) {} video.style.display = "none"; };
          card.addEventListener("mouseenter", play); card.addEventListener("focusin", play);
          card.addEventListener("mouseleave", stop); card.addEventListener("focusout", stop);
          video.addEventListener("error", stop); preview.appendChild(video);
        } else if (!asset) {
          // Missing video slot: dimmed poster plus a dashed drop hint.
          preview.appendChild(el("span", "media-missing-overlay", "+ Drop WebM"));
        }
      }
      card.appendChild(preview);
      card.appendChild(el("span", "media-card-status " + statusCls, statusText));
      return card;
    }
    async function uploadFile(file) {
      notice("validating and converting " + file.name + "...");
      const response = await fetch("/api/gallery/inbox?name=" + encodeURIComponent(file.name), {
        method: "POST", body: file,
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.error || "upload failed");
      return data;
    }
    async function uploadAndStage(file, setId, status, kind) {
      try {
        const item = await uploadFile(file);
        if (item.kind !== kind) throw new Error("a " + item.kind + " cannot fill a " + kind + " slot");
        await request("POST", "/api/gallery/sets/" + encodeURIComponent(setId) + "/stage", {
          status: status, kind: kind, inbox_id: item.id, revision: state.revision,
        });
        notice("staged " + file.name + " for " + status);
        await refresh();
      } catch (error) { notice(String(error), true); }
    }
    function slotCard(setId, mediaSet, status) {
      const slot = mediaSet.slots[status];
      const column = el("div", "status-column");
      column.appendChild(el("div", "status-lock", "locked · " + status.replace("_", " ")));
      ["photo", "video"].forEach((kind) => {
        const wrap = el("div", "slot-kind");
        const card = mediaPreview(kind, slot, mediaSet.label + " " + status);
        card.draggable = !!slot[kind];
        card.addEventListener("dragstart", (event) => event.dataTransfer.setData(
          SLOT_MIME, JSON.stringify({ set_id: setId, status: status, kind: kind })));
        card.addEventListener("dragover", (event) => { event.preventDefault(); card.classList.add("dragover"); });
        card.addEventListener("dragleave", () => card.classList.remove("dragover"));
        card.addEventListener("drop", async (event) => {
          event.preventDefault(); card.classList.remove("dragover");
          const raw = event.dataTransfer.getData(INBOX_MIME);
          try {
            const slotRaw = event.dataTransfer.getData(SLOT_MIME);
            if (slotRaw) {
              const source = JSON.parse(slotRaw);
              if (source.kind !== kind) throw new Error("photo and video slots cannot be mixed");
              await request("POST", "/api/gallery/sets/" + encodeURIComponent(setId) + "/stage", {
                status: status, kind: kind, source_set_id: source.set_id,
                source_status: source.status, revision: state.revision,
              });
              return await refresh();
            }
            if (!raw) throw new Error("Drop a Media Inbox item or matching slot on this card");
            const item = JSON.parse(raw);
            if (item.kind !== kind) throw new Error("a " + item.kind + " cannot fill a " + kind + " slot");
            await request("POST", "/api/gallery/sets/" + encodeURIComponent(setId) + "/stage", {
              status: status, kind: kind, inbox_id: item.inbox_id, revision: state.revision,
            });
            await refresh();
          } catch (error) { notice(String(error), true); }
        });
        const replace = el("button", "mini-btn", "Replace " + kind);
        const picker = document.createElement("input");
        picker.type = "file"; picker.accept = kind === "photo" ? ".png" : ".mp4,.webm"; picker.hidden = true;
        replace.addEventListener("click", () => picker.click());
        picker.addEventListener("change", () => picker.files[0] && uploadAndStage(picker.files[0], setId, status, kind));
        wrap.appendChild(card); wrap.appendChild(replace); wrap.appendChild(picker); column.appendChild(wrap);
      });
      return column;
    }
    function setRow(setId, mediaSet) {
      const changed = (state.changed_sets || []).indexOf(setId) >= 0;
      const row = el("section", "media-set-row" + (changed ? " is-changed" : ""));
      row.dataset.setId = setId;
      row.draggable = true;
      row.addEventListener("dragstart", (event) => event.dataTransfer.setData(SET_MIME, JSON.stringify({ set_id: setId })));
      const header = el("div", "media-set-head");
      header.appendChild(el("span", "set-drag", "::"));
      const title = el("div", "set-title");
      title.appendChild(el("strong", null, mediaSet.label));
      // Active bot target pills: which targets use this set right now.
      const assignedBots = assignedTargetsForSet(setId);
      const badgeWrap = el("span", "set-assigned-badges");
      if (assignedBots.length) {
        assignedBots.forEach((b) => {
          const pill = el("span", "set-bot-pill");
          pill.appendChild(el("span", "bot-dot"));
          pill.appendChild(document.createTextNode(b.label + " #" + b.id));
          badgeWrap.appendChild(pill);
        });
      } else {
        badgeWrap.appendChild(el("span", "set-bot-pill unassigned", "Unassigned set"));
      }
      title.appendChild(badgeWrap);
      title.appendChild(el("span", "set-complete", completeness(mediaSet)));
      header.appendChild(title);
      const assign = document.createElement("select");
      assign.className = "assign-select"; assign.setAttribute("aria-label", "Assign " + mediaSet.label + " to bot");
      assign.appendChild(new Option("Assign to...", ""));
      Object.keys(state.bot_targets).forEach((targetId) => assign.appendChild(new Option(state.bot_targets[targetId].label, targetId)));
      assign.addEventListener("change", async () => {
        if (!assign.value) return;
        try { await stageAssignment(assign.value, setId); } catch (error) { notice(String(error), true); }
      });
      header.appendChild(assign);
      const save = el("button", "mini-btn save", changed ? "Save set" : "Saved"); save.disabled = !changed;
      save.addEventListener("click", async () => {
        try { await request("POST", "/api/gallery/sets/" + encodeURIComponent(setId) + "/commit", { revision: state.revision }); await refresh(); }
        catch (error) { notice(String(error), true); }
      });
      header.appendChild(save);
      // Cancel THIS set's staged changes only (GAL-07: it used to discard every staged set and
      // bot-target edit through discard-all, and was enabled on unchanged sets).
      const cancel = el("button", "mini-btn", "Cancel"); cancel.disabled = !changed;
      cancel.addEventListener("click", async () => {
        try {
          await request("POST", "/api/gallery/sets/" + encodeURIComponent(setId) + "/discard",
            { revision: state.revision });
          notice("changes to " + mediaSet.label + " cancelled"); await refresh();
        } catch (error) { notice(String(error), true); }
      });
      header.appendChild(cancel);
      row.appendChild(header);
      const statuses = el("div", "status-grid");
      state.statuses.forEach((status) => statuses.appendChild(slotCard(setId, mediaSet, status)));
      row.appendChild(statuses); return row;
    }
    async function stageAssignment(targetId, setId) {
      await request("POST", "/api/gallery/assignments/stage", {
        target_id: targetId, set_id: setId, revision: state.revision,
      });
      notice("assignment staged; Save bot targets to activate"); await refresh();
    }
    function buildTerminalOptions(sel, targetId) {
      const savedPaneId = bindingsState.bindings[targetId] || "";
      // Use pending value if the key is explicitly present (even "" = cleared).
      // Only fall back to savedPaneId when the key is entirely absent from pendingBindings.
      const hasPending = Object.prototype.hasOwnProperty.call(pendingBindings, targetId);
      const effectivePaneId = hasPending ? (pendingBindings[targetId] || "") : savedPaneId;
      sel.textContent = "";
      sel.appendChild(new Option("Not explicitly assigned (automatic)", ""));
      (bindingsState.terminals || []).forEach((t) => {
        const short = t.pane_id.slice(0, 4);
        const label = [t.command || t.agent_kind || "terminal", "#" + short, t.cwd_base].filter(Boolean).join(" — ");
        sel.appendChild(new Option(label, t.pane_id));
      });
      // Add stale option if currently bound to a gone pane
      (bindingsState.stale || []).forEach((s) => {
        if (s.target_id === targetId) {
          const opt = new Option("Disconnected — #" + s.pane_id.slice(0, 4), s.pane_id);
          opt.classList ? opt.classList.add("stale-option") : null;
          sel.appendChild(opt);
        }
      });
      sel.value = effectivePaneId;
    }
    function updateBindingButtons() {
      document.querySelectorAll(".save-bindings-btn").forEach((b) => { b.disabled = !bindingsDirty; });
      document.querySelectorAll(".cancel-bindings-btn").forEach((b) => { b.disabled = !bindingsDirty; });
    }
    function targetCard(targetId, target) {
      const card = el("div", "target-card");
      card.dataset.targetId = targetId;
      const saved = state.saved_bot_targets[targetId] || {};
      if (target.set_id !== saved.set_id) card.classList.add("pending");

      // Header row: label + short ID + compact Rename/Remove micro-buttons (inline, not
      // stacked full-width bars — three bot cards fit the rail without scrolling).
      const cardHead = el("div", "target-card-head");
      const labelSpan = el("strong", "target-label", target.label);
      labelSpan.title = target.label;                 // full label reachable when ellipsized
      cardHead.appendChild(labelSpan);
      const idBadge = el("span", "target-id-badge", "#" + targetId);
      idBadge.title = "#" + targetId;
      cardHead.appendChild(idBadge);

      const headActions = el("div", "target-head-actions");
      const renameBtn = el("button", "mini-btn target-rename", "Rename");
      renameBtn.type = "button";
      renameBtn.addEventListener("click", async () => {
        const newLabel = window.prompt("New name for " + target.label, target.label);
        if (!newLabel || newLabel.trim() === target.label) return;
        try {
          await request("PATCH", "/api/gallery/targets/" + encodeURIComponent(targetId),
            { label: newLabel.trim(), revision: state.revision });
          notice("rename staged — Save bot targets to apply"); await refresh();
        } catch (error) { notice(String(error), true); }
      });
      headActions.appendChild(renameBtn);

      // Remove action (with confirmation)
      const totalTargets = Object.keys(state.bot_targets || {}).length;
      const removeBtn = el("button", "mini-btn target-remove", "Remove");
      removeBtn.type = "button";
      if (totalTargets <= 1) { removeBtn.disabled = true; removeBtn.title = "Cannot remove the last target"; }
      removeBtn.addEventListener("click", async () => {
        if (!window.confirm("Remove bot target \"" + target.label + "\"? The media set is NOT deleted.")) return;
        // Check both saved and pending (non-empty) bindings
        const hasSavedBinding = !!(bindingsState.bindings || {})[targetId];
        const hasPendingBinding = !!(pendingBindings[targetId]);
        if (hasSavedBinding || hasPendingBinding) {
          notice("Clear the terminal binding for " + target.label + " first, then save, then remove.", true);
          return;
        }
        try {
          await request("DELETE", "/api/gallery/targets/" + encodeURIComponent(targetId),
            { revision: state.revision });
          notice("deletion staged — Save bot targets to apply"); await refresh();
        } catch (error) { notice(String(error), true); }
      });
      headActions.appendChild(removeBtn);
      cardHead.appendChild(headActions);
      card.appendChild(cardHead);

      // Seamless #02070f obsidian stage: floating set pill + robot preview + completeness pill,
      // blended so no rectangular box seam shows around the robot PNG's own corners.
      const mediaSet = setById(target.set_id);
      const stageBox = el("div", "target-stage-box");
      const setBadge = el("span", "target-set", mediaSet ? mediaSet.label : "Unassigned");
      setBadge.title = "Click to focus " + (mediaSet ? mediaSet.label : "set") + " in the library";
      setBadge.addEventListener("click", () => {
        if (!target.set_id) return;
        activeSetFilter = activeSetFilter === target.set_id ? "all" : target.set_id;
        render();
      });
      stageBox.appendChild(setBadge);
      if (mediaSet) {
        const image = document.createElement("img"); image.alt = mediaSet.label;
        image.src = resolvedPhoto(mediaSet, "idle") || "";
        stageBox.appendChild(image);
        stageBox.appendChild(el("span", "target-count", completeness(mediaSet)));
      }
      card.appendChild(stageBox);

      if (target.set_id !== saved.set_id) {
        card.appendChild(el("span", "pending-badge", "Pending assignment → " + (mediaSet ? mediaSet.label : "")));
      }

      // Terminal selector — disabled for targets that are staged but not yet committed
      // to the manifest (they cannot be bound until the manifest commit succeeds).
      const isNewlyStagedTarget = !state.saved_bot_targets[targetId];
      // Label + binding status share ONE header row above the selector.
      const termHead = el("div", "target-terminal-head");
      const selLabel = el("label", "target-terminal-label");
      selLabel.setAttribute("for", "term-sel-" + targetId);
      selLabel.textContent = "Terminal:";
      termHead.appendChild(selLabel);
      const boundPaneId = (bindingsDirty ? pendingBindings[targetId] : bindingsState.bindings[targetId]) || "";
      const isStale = boundPaneId && (bindingsState.stale || []).some((s) => s.target_id === targetId);
      const isExplicit = !!boundPaneId && !isStale;
      const statusText = isStale ? "Disconnected" : (isExplicit ? "Explicit" : "Automatic");
      termHead.appendChild(el("span", "binding-status binding-" + statusText.toLowerCase(), statusText));
      card.appendChild(termHead);

      const sel = el("select", "target-terminal-select");
      sel.id = "term-sel-" + targetId;
      sel.dataset.targetId = targetId;
      sel.setAttribute("aria-label", "Terminal for " + target.label);
      if (isNewlyStagedTarget) {
        sel.disabled = true;
        sel.title = "Save bot targets first to enable terminal assignment for this new target";
      }
      buildTerminalOptions(sel, targetId);

      sel.addEventListener("change", () => {
        // Store "" as an explicit clear sentinel — do NOT delete the key.
        // Deleting would allow the 4s poll to visually restore the old pane ID.
        pendingBindings[targetId] = sel.value;
        // Dirty when any pending value differs from saved (comparing "" vs absent as different).
        const savedBindings = bindingsState.bindings || {};
        let dirty = false;
        for (const [k, v] of Object.entries(pendingBindings)) {
          if (v !== (savedBindings[k] || "")) { dirty = true; break; }
        }
        if (!dirty) {
          for (const k of Object.keys(savedBindings)) {
            if ((pendingBindings[k] || "") !== savedBindings[k]) { dirty = true; break; }
          }
        }
        bindingsDirty = dirty;
        updateBindingButtons();
      });
      card.appendChild(sel);

      // Runtime chip grid — click a chip to toggle this target as the auto-default for that runtime
      const runtimeSection = el("div", "target-runtime-section");
      runtimeSection.appendChild(el("span", "target-runtime-title", "Auto-connects when:"));
      const chipGrid = el("div", "runtime-chip-grid");
      KNOWN_RUNTIMES.forEach((runtime) => {
        const currentTarget = (bindingsState.runtime_map || {})[runtime];
        const isChecked = currentTarget === targetId;
        const chip = el("button", "runtime-chip" + (isChecked ? " checked" : ""), (isChecked ? "✓ " : "") + runtime);
        chip.type = "button";
        chip.dataset.runtime = runtime;
        chip.title = isChecked
          ? runtime + " defaults to this bot — click to remove"
          : runtime + " — click to set this bot as default";
        chip.addEventListener("click", async () => {
          const nowChecked = chip.classList.contains("checked");
          const newMap = Object.assign({}, bindingsState.runtime_map || {});
          if (nowChecked) { delete newMap[runtime]; } else { newMap[runtime] = targetId; }
          try {
            await request("PUT", "/api/gallery/runtime-map",
              { revision: bindingsState.revision, runtime_map: newMap });
            await refreshBindings();
          } catch (error) { notice(String(error), true); }
        });
        chipGrid.appendChild(chip);
      });
      runtimeSection.appendChild(chipGrid);
      card.appendChild(runtimeSection);

      card.addEventListener("dragover", (event) => { event.preventDefault(); card.classList.add("dragover"); });
      card.addEventListener("dragleave", () => card.classList.remove("dragover"));
      card.addEventListener("drop", async (event) => {
        event.preventDefault(); card.classList.remove("dragover");
        try { const item = JSON.parse(event.dataTransfer.getData(SET_MIME)); await stageAssignment(targetId, item.set_id); }
        catch (error) { notice(String(error), true); }
      });
      return card;
    }
    function inboxCard(item) {
      const card = el("div", "v2-inbox-card"); card.draggable = true;
      const media = item.kind === "photo" ? document.createElement("img") : document.createElement("video");
      media.src = item.preview_url; if (item.kind === "video") { media.muted = true; media.playsInline = true; }
      card.appendChild(media); card.appendChild(el("span", "v2-inbox-name", item.name));
      card.appendChild(el("span", "v2-inbox-meta", item.kind + " · " + item.width + "×" + item.height));
      const remove = el("button", "v2-inbox-remove", "×");
      remove.type = "button"; remove.title = "Remove this unassigned item from Media Inbox";
      remove.setAttribute("aria-label", "Remove " + item.name + " from Media Inbox");
      remove.addEventListener("click", async (event) => {
        event.preventDefault(); event.stopPropagation();
        try {
          await request("DELETE", "/api/gallery/inbox/" + encodeURIComponent(item.id));
          notice("removed " + item.name + " from Media Inbox"); await refresh();
        } catch (error) { notice(String(error), true); }
      });
      card.appendChild(remove);
      card.addEventListener("dragstart", (event) => event.dataTransfer.setData(
        INBOX_MIME, JSON.stringify({ inbox_id: item.id, kind: item.kind })));
      return card;
    }
    function render() {
      // A re-render must not reset transient UI: keep the targets drawer open and the
      // half-typed "+ Add bot target" name (it used to close the drawer and lose the text,
      // while addTargetFormOpen stayed true so the next click CLOSED the form).
      const drawerWasOpen = deck.classList.contains("targets-open");
      const prevAddName = ((deck.querySelector(".target-add-form input") || {}).value) || "";
      deck.textContent = ""; deck.className = "gallery-v2" + (drawerWasOpen ? " targets-open" : "");
      // A filter pointing at a set that no longer exists (a new empty set discarded by
      // Cancel media changes) falls back to All Sets instead of rendering a blank library.
      if (activeSetFilter !== "all" && !(state.sets && state.sets[activeSetFilter])) activeSetFilter = "all";
      const toolbar = el("div", "gallery-v2-toolbar");
      const drawer = el("button", "btn target-drawer-toggle", "Bot targets");
      drawer.addEventListener("click", () => deck.classList.toggle("targets-open")); toolbar.appendChild(drawer);

      // Quick-Jump Set Filter Bar: All Sets (N) + R1 <label> .. RN <label>.
      // <= 8 sets render full pills; > 8 sets drop "Robot" and switch to compact numbers
      // so 20+ sets still fit one row (title carries "<label> (<set_id>)").
      const setKeys = Object.keys(state.sets || {});
      const compact = setKeys.length > 8;
      const quickNav = el("div", "set-quick-nav" + (compact ? " compact-numbers" : ""));
      const allPill = el("button", "set-jump-pill" + (activeSetFilter === "all" ? " active" : ""),
        "All Sets (" + setKeys.length + ")");
      allPill.type = "button";
      allPill.title = "Show every media set";
      allPill.addEventListener("click", () => { activeSetFilter = "all"; render(); });
      quickNav.appendChild(allPill);
      setKeys.forEach((sid, idx) => {
        const ms = state.sets[sid];
        const numStr = String(idx + 1);
        const pill = el("button", "set-jump-pill" + (compact ? " num-pill" : "") +
          (activeSetFilter === sid ? " active" : ""));
        pill.type = "button";
        pill.title = ms.label + " (" + sid + ")";
        if (compact) {
          // Compact mode shows the POSITION number only (1..N), never a label-derived
          // number — a second set labelled "Robot 3" would otherwise duplicate pill "3".
          pill.textContent = numStr;
        } else {
          pill.appendChild(el("span", "pill-code", "R" + numStr));
          pill.appendChild(document.createTextNode(ms.label));
        }
        pill.addEventListener("click", () => {
          activeSetFilter = activeSetFilter === sid ? "all" : sid;
          render();
        });
        quickNav.appendChild(pill);
      });
      toolbar.appendChild(quickNav);

      toolbar.appendChild(el("span", "gal-v2-status", ""));
      const statusSpan = toolbar.querySelector(".gal-v2-status");
      statusSpan.id = "gal-v2-status";
      statusSpan.textContent = lastNotice.message;                 // survive the rebuild (see notice())
      statusSpan.title = lastNotice.message;                       // full text when ellipsized
      statusSpan.className = "gal-v2-status" + (lastNotice.bad ? " bad" : "");

      // Terminal bindings save/cancel — grouped under TERMINALS
      toolbar.appendChild(el("span", "toolbar-group-label", "Terminals"));
      const saveBindings = el("button", "btn save-bindings-btn", "Save terminal assignments");
      saveBindings.disabled = !bindingsDirty;
      saveBindings.addEventListener("click", async () => {
        try {
          // Strip "" sentinel values before sending — the server expects only
          // target_id keys that are actually bound (empty string is the client
          // representation of "explicitly unassigned", not a valid pane ID).
          const cleanBindings = {};
          for (const [k, v] of Object.entries(pendingBindings)) {
            if (v) cleanBindings[k] = v;
          }
          await request("PUT", "/api/gallery/bindings", {
            revision: bindingsState.revision, bindings: cleanBindings });
          bindingsDirty = false;
          notice("Terminal assignments saved");
          await refreshBindings();
          render();
        } catch (error) { notice(String(error), true); }
      });
      const cancelBindings = el("button", "btn cancel-bindings-btn", "Cancel terminal changes");
      cancelBindings.disabled = !bindingsDirty;
      cancelBindings.addEventListener("click", async () => {
        // Reset to server state, removing all "" sentinel clears.
        pendingBindings = Object.assign({}, bindingsState.bindings);
        bindingsDirty = false;
        updateBindingButtons();
        await refreshBindings();
        notice("Terminal changes cancelled");
        render();
      });
      toolbar.appendChild(saveBindings); toolbar.appendChild(cancelBindings);

      toolbar.appendChild(el("span", "toolbar-divider"));

      // Manifest (bot targets + set assignments) save/cancel — grouped under TARGETS & MEDIA
      toolbar.appendChild(el("span", "toolbar-group-label", "Targets & Media"));
      const saveBotTargets = el("button", "btn save-targets-btn", "Save bot targets");
      saveBotTargets.disabled = !state.manifest_pending;
      saveBotTargets.addEventListener("click", async () => {
        try { await request("POST", "/api/gallery/targets/commit", { revision: state.revision }); await refresh(); }
        catch (error) { notice(String(error), true); }
      });
      const cancelMedia = el("button", "btn cancel-targets-btn", "Cancel media changes");
      cancelMedia.disabled = !state.manifest_pending;
      cancelMedia.addEventListener("click", async () => {
        try { await request("POST", "/api/gallery/discard-all"); await refresh(); }
        catch (error) { notice(String(error), true); }
      });
      toolbar.appendChild(saveBotTargets); toolbar.appendChild(cancelMedia); deck.appendChild(toolbar);

      const layout = el("div", "gallery-v2-layout");
      const rail = el("aside", "target-rail");
      // phone/tablet drawer: its own Close — the open rail can cover the toolbar toggle (GAL-08)
      const railClose = el("button", "mini-btn target-rail-close", "✕ Close");
      railClose.type = "button";
      railClose.addEventListener("click", () => deck.classList.remove("targets-open"));
      rail.appendChild(railClose);
      // Rail header: title + target count pill
      const railHeader = el("div", "target-rail-header");
      const railTitle = el("h2", null, "Bot targets");
      railTitle.appendChild(el("span", "rail-count-pill", String(Object.keys(state.bot_targets || {}).length)));
      railHeader.appendChild(railTitle);
      rail.appendChild(railHeader);

      // Add bot target button + inline form
      const addTargetBtn = el("button", "mini-btn add target-add-btn", "+ Add bot target");
      addTargetBtn.type = "button";
      addTargetBtn.setAttribute("aria-expanded", "false");
      const addForm = el("div", "target-add-form"); addForm.hidden = true;
      addForm.setAttribute("role", "form");
      addForm.setAttribute("aria-label", "Add bot target");
      const nameLabel = el("label", null, "Name: ");
      nameLabel.setAttribute("for", "new-target-name");
      const nameInput = document.createElement("input");
      nameInput.type = "text"; nameInput.id = "new-target-name"; nameInput.placeholder = "Bot name";
      nameInput.maxLength = 80; nameInput.className = "target-add-name";
      nameLabel.appendChild(nameInput); addForm.appendChild(nameLabel);
      const setLabel = el("label", null, " Set: ");
      setLabel.setAttribute("for", "new-target-set");
      const setSelect = document.createElement("select");
      setSelect.id = "new-target-set"; setSelect.className = "target-add-set";
      setSelect.appendChild(new Option("Choose set...", ""));
      Object.keys(state.sets || {}).forEach((sid) => {
        const ms = state.sets[sid];
        const complete = state.statuses.every((status) => ms.slots[status].photo || ms.slots[status].resolved_photo_url);
        if (complete) setSelect.appendChild(new Option(ms.label, sid));
      });
      setLabel.appendChild(setSelect); addForm.appendChild(setLabel);
      const createBtn = el("button", "mini-btn send", "Create"); createBtn.type = "button";
      const cancelAdd = el("button", "mini-btn", "Cancel"); cancelAdd.type = "button";
      createBtn.addEventListener("click", async () => {
        const label = nameInput.value.trim();
        const setId = setSelect.value;
        if (!label) { notice("Bot name is required", true); nameInput.focus(); return; }
        if (!setId) { notice("Choose a complete media set", true); setSelect.focus(); return; }
        try {
          await request("POST", "/api/gallery/targets", { label, set_id: setId, revision: state.revision });
          notice("bot target staged — Save bot targets to apply");
          addTargetBtn.setAttribute("aria-expanded", "false");
          addForm.hidden = true; addTargetFormOpen = false;
          await refresh();
        } catch (error) { notice(String(error), true); }
      });
      cancelAdd.addEventListener("click", () => {
        addForm.hidden = true; addTargetBtn.setAttribute("aria-expanded", "false"); addTargetFormOpen = false;
      });
      addForm.appendChild(createBtn); addForm.appendChild(cancelAdd);
      addTargetBtn.addEventListener("click", () => {
        addTargetFormOpen = !addTargetFormOpen; addForm.hidden = !addTargetFormOpen;
        addTargetBtn.setAttribute("aria-expanded", String(addTargetFormOpen));
        if (addTargetFormOpen) nameInput.focus();
      });
      rail.appendChild(addTargetBtn); rail.appendChild(addForm);
      addForm.hidden = !addTargetFormOpen;
      addTargetBtn.setAttribute("aria-expanded", String(addTargetFormOpen));
      if (addTargetFormOpen && prevAddName) nameInput.value = prevAddName;

      Object.keys(state.bot_targets || {}).forEach((id) => rail.appendChild(targetCard(id, state.bot_targets[id])));
      layout.appendChild(rail);
      const library = el("div", "media-library");
      const inbox = el("section", "media-inbox-v2");
      const inboxHead = el("div", "media-inbox-head");
      inboxHead.appendChild(el("h2", null, "Media Inbox"));
      const photoFmt = (state.formats && state.formats.photo) || { max_mb: 12 };
      const videoFmt = (state.formats && state.formats.video) || { max_mb: 40 };
      // Compact staging dock: format specs, ? Info, + Add media and + New empty set all
      // live on ONE head row; the drop dock below stays slim.
      inboxHead.appendChild(el("div", "media-format-summary",
        "PNG photos up to " + photoFmt.max_mb + " MB · MP4/WebM videos up to " + videoFmt.max_mb + " MB · 480×480 required"));
      const info = el("button", "mini-btn inbox-info", "? Info");
      info.type = "button"; info.setAttribute("aria-expanded", String(helpOpen));
      info.title = "What Media Inbox and Add media do";
      const picker = document.createElement("input"); picker.type = "file"; picker.multiple = true; picker.accept = ".png,.mp4,.webm"; picker.hidden = true;
      const add = el("button", "mini-btn add", "+ Add media");
      add.title = "Upload PNG photos or MP4/WebM videos into Media Inbox";
      add.addEventListener("click", () => picker.click());
      picker.addEventListener("change", async () => { for (const file of Array.from(picker.files)) { try { await uploadFile(file); } catch (error) { notice(String(error), true); } } await refresh(); });
      const addSet = el("button", "mini-btn add", "+ New empty set");
      addSet.title = "Creates seven empty status slots. Add photos/videos, Save set, then assign it to a bot.";
      addSet.addEventListener("click", async () => {
        const label = window.prompt("Set label", "New robot set"); if (!label) return;
        try { await request("POST", "/api/gallery/sets", { label: label, revision: state.revision }); await refresh(); }
        catch (error) { notice(String(error), true); }
      });
      inboxHead.appendChild(info); inboxHead.appendChild(add); inboxHead.appendChild(addSet); inboxHead.appendChild(picker);
      inbox.appendChild(inboxHead);
      const help = el("div", "media-inbox-help"); help.hidden = !helpOpen;
      help.appendChild(el("strong", null, "How media moves"));
      const steps = document.createElement("ol");
      [
        "Add media validates the file and stores it here; it does not change a bot or set.",
        "Drag an inbox card onto the matching photo/video slot, or use Replace photo / Replace video for a direct upload.",
        "Review the preview and click Save set. The inbox copy remains until you remove it.",
        "Assign the completed set to a bot and click Save assignments.",
      ].forEach((text) => { const li = document.createElement("li"); li.textContent = text; steps.appendChild(li); });
      help.appendChild(steps); inbox.appendChild(help);
      info.addEventListener("click", () => {
        helpOpen = !helpOpen;
        help.hidden = !helpOpen;
        info.setAttribute("aria-expanded", String(helpOpen));
      });
      const inboxGrid = el("div", "v2-inbox-grid");
      const inboxItems = (state.inbox || []).filter((item) => item.id);
      if (!inboxItems.length) inboxGrid.appendChild(el("div", "media-inbox-empty",
        "No uploaded media yet. Use Add media, or use Replace photo/video inside a set. (+ New empty set: Creates seven empty status slots.)"));
      inboxItems.forEach((item) => inboxGrid.appendChild(inboxCard(item)));
      inbox.appendChild(inboxGrid); library.appendChild(inbox);
      // Filter the library by the toolbar quick-nav pill (click a pill again / All Sets -> all).
      Object.keys(state.sets || {}).forEach((setId) => {
        if (activeSetFilter !== "all" && activeSetFilter !== setId) return;
        library.appendChild(setRow(setId, state.sets[setId]));
      });
      layout.appendChild(library); deck.appendChild(layout);
      const count = document.getElementById("h-bots"); if (count) count.textContent = Object.keys(state.bot_targets || {}).length;
    }
    deck.addEventListener("dragover", (event) => event.preventDefault());
    // Initial load: bindings first so selectors render correctly, then gallery state
    // Poll terminal options every 4 seconds without overwriting unsaved selector changes. The poll
    // starts once the first load has answered, so the two never overlap (audit, rework #1).
    let bindingsPoll = null;
    let leaving = false;
    refreshBindings().then(() => refresh()).catch(() => {}).then(() => {
      if (!leaving) bindingsPoll = awaitedEvery(() => refreshBindings(), 4000);
    });
    // Clean up poll when navigating away
    window.addEventListener("pagehide", () => { leaving = true; if (bindingsPoll) bindingsPoll.stop(); },
                            { once: true });
  }

  // HGC Gallery: HologramChat avatar heads, head-file inserts, preview drops, and target defaults.
  function startGcgGallery(opts) {
    wireRestartButtons();
    opts = opts || {};
    const deck = document.getElementById("gcg-deck");
    if (!deck) return;
    let catalog = { section_title: "HoloChat Avatars", targets: [], heads: [] };
    const TARGET_ORDER = ["cli", "local_llm"];
    const TARGET_FALLBACKS = {
      cli: { id: "cli", label: "CLI/coding-agent head" },
      local_llm: { id: "local_llm", label: "Local-LLM head" }
    };
    const TARGET_PREFERRED_HEAD = { cli: "lumencore", local_llm: "sagenode" };

    let lastNotice = { message: "", bad: false };   // re-applied by render() — see the CLI Gallery's notice()
    function notice(message, bad) {
      lastNotice = { message: message || "", bad: !!bad };
      const node = document.getElementById("gcg-status");
      if (node) { node.textContent = message || ""; node.className = "gal-v2-status" + (bad ? " bad" : ""); }
    }
    function formatBytes(bytes) {
      const n = Number(bytes) || 0;
      if (!n) return "";
      if (n >= 1024 * 1024) return Math.round(n / 1024 / 1024) + " MB";
      return Math.max(1, Math.round(n / 1024)) + " KB";
    }
    // The VOICE inventory is the sidecar's /tts_catalog — the same one Settings reads (design
    // contract 5: one inventory, no second list anywhere). Fetched live so a head can only be
    // assigned a voice that actually exists right now (chatterbox voices appear only while its
    // server is up). Sidecar down -> ttsCatalog stays null: the gallery still renders, the selects
    // go read-only, and existing assignments still show.
    const TTS_BASE = "http://127.0.0.1:" + ((typeof window !== "undefined" && window.SUITE_SIDECAR_PORT) || 8178);
    let ttsCatalog = null;
    let ttsCatalogError = "";
    async function refreshTtsCatalog() {
      // bounded: a hung sidecar must not hold the page (the first paint no longer waits for it)
      const ctrl = (typeof AbortController === "function") ? new AbortController() : null;
      const timer = ctrl ? setTimeout(() => ctrl.abort(), 4000) : null;
      try {
        const r = await fetch(TTS_BASE + "/tts_catalog", { cache: "no-store", signal: ctrl ? ctrl.signal : undefined });
        const d = await r.json();
        ttsCatalog = (d && d.ok) ? d : null;
        ttsCatalogError = ttsCatalog ? "" : "voice catalog unavailable";
      } catch (error) {
        ttsCatalog = null;
        ttsCatalogError = "voice catalog unavailable — the voice sidecar (" + TTS_BASE + ") is down";
      } finally {
        if (timer) clearTimeout(timer);
      }
    }
    // The SPEAKING ENGINE is one server-owned preference (GET /api/heads/voice_settings — the value
    // Observatory Settings and the desktop Station's Settings tab both write, and the desktop app
    // speaks with). Re-read on focus and every 5 s while visible, so a change made in either
    // Settings surface shows here without a reload. Unreachable -> engine unknown, said so.
    let voiceSettings = null;
    let voiceSettingsError = "";
    async function refreshVoiceSettings() {
      try {
        if (!window.HoloVoice || !window.HoloVoice.loadVoiceSettings) throw new Error("voice.js not loaded");
        voiceSettings = await window.HoloVoice.loadVoiceSettings();
        voiceSettingsError = "";
      } catch (error) {
        voiceSettings = null;
        voiceSettingsError = "speaking engine unknown — voice settings unavailable (" +
          String(error && error.message ? error.message : error) + ")";
      }
    }
    function voiceSettingsKey() {
      return voiceSettings ? (voiceSettings.tts_engine + "#" + voiceSettings.revision) : ("err:" + voiceSettingsError);
    }
    // WHY Chatterbox is not up: the readiness both Settings surfaces show. "" = unknown.
    let chatterboxState = "";
    async function refreshChatterboxState() {
      try {
        const r = await fetch("/api/voice/engines", { cache: "no-store" });
        const d = await r.json();
        chatterboxState = (d && d.engines && d.engines.chatterbox && d.engines.chatterbox.state) || "";
      } catch (error) {
        chatterboxState = "";
      }
    }
    function voiceStateKey() {
      return JSON.stringify([voiceSettingsKey(), ttsCatalogError, ttsCatalog && ttsCatalog.engines, chatterboxState]);
    }
    // Chatterbox comes and goes while the page is open (Start / Stop in Settings), so a gallery on
    // it re-reads the catalog too. A gallery on Kokoro has nothing that changes and stays quiet.
    async function pollVoiceSettings() {
      if (document.hidden || !catalog) return;
      const before = voiceStateKey();
      await refreshVoiceSettings();
      if (settingsEngine() === "chatterbox") {
        await refreshTtsCatalog();
        if (!engineAvailable("chatterbox")) await refreshChatterboxState();
      }
      if (voiceStateKey() !== before) render();
    }
    // Load failures are VISIBLE (GCG-07): a failed / ok:false catalog is never drawn as "no heads",
    // and the 'loading…' placeholder never stays forever.
    let rendered = false;
    function showLoadError(message) {
      if (rendered) { notice("could not reload the heads: " + message, true); return; }
      deck.textContent = "";
      const box = el("div", "gal-v2-load-error");
      box.appendChild(el("strong", null, "The HGC Gallery could not load."));
      box.appendChild(el("div", null, message));
      const retry = el("button", "btn", "Retry");
      retry.addEventListener("click", () => refresh());
      box.appendChild(retry);
      deck.appendChild(box);
    }
    async function refresh() {
      let response, data = null;
      try {
        response = await fetch("/api/gcg-gallery/heads", { cache: "no-store" });
        data = await response.json().catch(() => null);
      } catch (error) { showLoadError(String(error)); return; }
      if (!response.ok || !data || data.ok === false) {
        const errs = (data && Array.isArray(data.errors) ? data.errors : [])
          .map((e) => (e && (e.id ? e.id + ": " : "") + (e && e.error))).filter(Boolean);
        showLoadError([(data && (data.error || data.detail)) || ("HTTP " + response.status)]
          .concat(errs).join(" — "));
        return;
      }
      catalog = data;
      render();                                    // paint now; the engine + voice catalog follow
      rendered = true;
      await Promise.all([refreshVoiceSettings(), refreshTtsCatalog()]);
      if (settingsEngine() === "chatterbox" && !engineAvailable("chatterbox")) await refreshChatterboxState();
      render();
    }
    async function uploadHeadAsset(slug, kind, file) {
      if (!slug || !kind || !file) return;
      notice("uploading " + file.name + "...");
      const url = "/api/gcg-gallery/heads/" + encodeURIComponent(slug) + "/asset" +
        "?kind=" + encodeURIComponent(kind) + "&filename=" + encodeURIComponent(file.name || "");
      const response = await fetch(url, { method: "POST", body: file });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.ok) throw new Error(data.error || "upload failed");
      notice("saved " + kind + " for " + slug);
      await refresh();
    }
    function assetChip(asset) {
      asset = asset || {};
      const chip = el("span", "avatar-asset-chip " + (asset.exists ? "ready" : "missing"));
      chip.appendChild(el("strong", null, asset.label || asset.key || "Asset"));
      chip.appendChild(el("span", null, [asset.file || "missing", asset.exists ? "ready" : "missing", formatBytes(asset.bytes)].filter(Boolean).join(" · ")));
      return chip;
    }
    function selectedBadge(targetId) {
      // The FACT, not a capability (card-cleanup ruling): only the head actually selected for a
      // target says so; unselected heads show nothing (their "Set as … default" button is the
      // quiet select action).
      const label = targetId === "cli" ? "Selected as coding agent"
                  : (targetId === "local_llm" ? "Selected as local-LLM" : "Selected as " + targetId);
      return el("span", "gcg-selected-badge", label);
    }
    function headId(avatar) {
      return avatar && (avatar.id || avatar.slug || "");
    }
    function targetSlots() {
      const byId = {};
      (catalog.targets || []).forEach((target) => { if (target && target.id) byId[target.id] = target; });
      return TARGET_ORDER.map((id) => {
        const target = byId[id] || TARGET_FALLBACKS[id] || { id: id, label: id };
        const label = id === "cli" ? "CLI/coding-agent head" : (id === "local_llm" ? "Local-LLM head" : (target.label || id));
        return Object.assign({}, target, { label: label });
      });
    }
    function headById(heads, id) {
      return heads.find((avatar) => headId(avatar) === id) || null;
    }
    function firstFreeHeadId(heads, used) {
      // never hand one head to both slots (its Swap buttons were dead): no free head = empty slot
      const avatar = heads.find((head) => !used.has(headId(head)));
      return avatar ? headId(avatar) : "";
    }
    function normalizedLeadingMap(heads) {
      heads = heads || [];
      const saved = catalog.assignments || {};
      const valid = new Set(heads.map(headId).filter(Boolean));
      const slots = targetSlots();
      const used = new Set();
      const map = {};
      slots.forEach((slot, index) => {
        let id = saved[slot.id] || TARGET_PREFERRED_HEAD[slot.id] || "";
        if (!valid.has(id)) id = heads[index] ? headId(heads[index]) : "";
        if (id && used.has(id)) id = firstFreeHeadId(heads, used);
        if (!id) id = firstFreeHeadId(heads, used);
        map[slot.id] = id;
        if (id) used.add(id);
      });
      return map;
    }
    // NOTE: head selection is gallery-only now (row-18). Setting a default POSTs the server
    // assignment (below) and the desktop heads RESOLVE from that on their next feed poll — there is
    // no per-lane browser override (that 2nd source of truth is gone, and so is the browser chat).
    async function swapLeadingHead(targetId, nextHeadId) {
      const heads = (catalog.heads || []).filter((avatar) => avatar && headId(avatar));
      const map = normalizedLeadingMap(heads);
      const currentHeadId = map[targetId] || "";
      if (!targetId || !nextHeadId) return;
      if (currentHeadId === nextHeadId) { notice(nextHeadId + " is already the " + targetId + " default"); return; }
      const nextHead = headById(heads, nextHeadId);
      notice("setting " + ((nextHead && nextHead.name) || nextHeadId) + " as " + targetId + " default...");
      try {
        const response = await fetch(
          "/api/gcg-gallery/targets/" + encodeURIComponent(targetId) + "/head/" + encodeURIComponent(nextHeadId),
          { method: "POST", cache: "no-store" }
        );
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.ok) throw new Error(data.error || "swap failed");
        catalog = data.catalog || catalog;
        // Say where the head that left this slot went, so it never looks like it vanished.
        const leftHead = headById(heads, currentHeadId);
        const leftName = leftHead ? (leftHead.name || currentHeadId) : "";
        const whereItWent = !leftName ? ""
          : (Object.values(map).includes(nextHeadId) ? " — swapped with " + leftName
          : " — " + leftName + " moved to Swap Placeholders below");
        notice("saved " + ((nextHead && nextHead.name) || nextHeadId) + " as " + targetId + " default" + whereItWent);
        render();
      } catch (error) {
        notice(String(error), true);
      }
    }
    // ---- per-head SPEAKING VOICE — the picker FOLLOWS the Settings engine ---------------------
    // Settings owns the ONE active engine (voice.js globalPick — always kokoro or chatterbox, no
    // Auto). This picker lists THAT engine's assignable voices and writes THAT engine's slot in the
    // head's per-engine voice map (head.json "voice": {kokoro, chatterbox}) — the other engine's
    // pick is untouched, so switching engines and back restores it. The two engines list from
    // different sources because they own voices differently: chatterbox from catalog.custom_voices
    // (the server's DISK inventory of heads/*/voice/ref.wav clones — any head may take any of them);
    // kokoro from the live /tts_catalog's full installed voice list (the same feed Settings used).
    // Whether a pick can speak RIGHT NOW is shown too — a broken/off assignment fails honestly at
    // speak time (the sidecar 502s a pinned engine+voice pair), never substitutes another voice.
    function headVoice(avatar) { return (avatar && avatar.voice) || {}; }
    function customVoices() { return (catalog && catalog.custom_voices) || []; }
    function kokoroVoices() {
      const entry = ttsCatalog && ttsCatalog.engines && ttsCatalog.engines.kokoro;
      return (entry && entry.voices) || [];
    }
    function engineAvailable(engine) {
      const entry = ttsCatalog && ttsCatalog.engines && ttsCatalog.engines[engine];
      return !!(entry && entry.available);
    }
    const CHATTERBOX_NOT_UP = {
      stopped: "Chatterbox is installed but not started — press Start in Settings → HologramChat",
      starting: "Chatterbox is starting",
      stopping: "Chatterbox is stopping",
      installing: "Chatterbox is still installing — see Settings → HologramChat",
      repairing: "Chatterbox is being repaired — see Settings → HologramChat",
      "not-installed": "Chatterbox is not installed — Settings → HologramChat offers Install",
    };
    function engineOffline(engine) {
      // WHY a pick isn't speakable right now — "" when it is.
      if (!ttsCatalog) return ttsCatalogError || "voice sidecar (" + TTS_BASE + ") unreachable";
      if (!engineAvailable(engine)) {
        return engine === "chatterbox"
          ? (CHATTERBOX_NOT_UP[chatterboxState] || "the Chatterbox voice service is not ready — Settings → HologramChat shows why")
          : engine + " is not available";
      }
      return "";
    }
    function globalPick() {
      // The server-owned speaking engine (voiceSettings), read through voice.js's one rule.
      if (window.HoloVoice && window.HoloVoice.globalVoicePick) return window.HoloVoice.globalVoicePick(voiceSettings);
      return { engine: "" };
    }
    function settingsEngine() { return globalPick().engine; }   // kokoro | chatterbox | "" (unknown)
    function kokoroDefault() {
      const entry = ttsCatalog && ttsCatalog.engines && ttsCatalog.engines.kokoro;
      return (entry && entry.default) || "";
    }
    function resolvePick(voices, engine) {
      if (window.HoloVoice && window.HoloVoice.resolveVoicePick) {
        return window.HoloVoice.resolveVoicePick({ engine: engine, voices: voices });
      }
      return { engine: engine, voice: (voices && voices[engine]) || "" };
    }
    function voiceWords(engine, voice) {
      if (voice) return engine + " · " + voice;
      if (engine === "kokoro") return "kokoro · " + (kokoroDefault() || "its default voice");
      return engine + " · no voice";
    }
    async function assignVoice(slug, engine, voiceId, sel) {
      notice("saving voice for " + slug + "…");
      try {
        const response = await fetch("/api/gcg-gallery/heads/" + encodeURIComponent(slug) + "/voice", {
          method: "POST", cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ engine: engine, id: voiceId })
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.ok) {
          // The server hands back the VALID list with its 400 — show it instead of a bare "no".
          const valid = (data.valid || []).length ? " · valid: " + data.valid.join(", ") : "";
          throw new Error((data.error || "voice assign failed") + valid);
        }
        catalog = data.catalog || catalog;
        notice("saved — " + slug + " speaks with " + voiceWords(engine, voiceId));
        render();
      } catch (error) {
        notice(String(error && error.message ? error.message : error), true);
        if (sel) sel.classList.add("bad");
      }
    }
    function voiceTruthLine(avatar, voices, engine) {
      // ONE line of voice truth per head (card-cleanup ruling): what THIS head will actually do
      // when its lane speaks — the same precedence the desktop app speaks by (resolveVoicePick), classified
      // into the honest states the operator cares about. Never a silent substitution story.
      const effective = resolvePick(voices, engine);
      const line = el("div", "gcg-voice-truth");
      if (!effective.voice && engine === "chatterbox") {
        // Chatterbox has no default voice: no clone assigned is an explicit SETUP state.
        line.textContent = "no Chatterbox voice assigned — this head's speech FAILS on chatterbox " +
          "until you pick a cloned voice above (Chatterbox has no default voice; nothing is substituted)";
        line.classList.add("bad");
      } else if (!effective.voice) {
        line.textContent = "using default — no voice set (speaks " + voiceWords(engine, "") + ")";
        line.classList.add("default");
      } else if (engine === "chatterbox") {
        const custom = customVoices().find(function (v) { return v.id === effective.voice; });
        if (!custom) {
          line.textContent = "assigned custom voice “" + effective.voice + "” (chatterbox) is BROKEN — " +
            "its reference file is missing on disk; this head's speech will FAIL with that exact " +
            "error (no substitute voice)";
          line.classList.add("bad");
        } else {
          const offline = engineOffline("chatterbox");
          if (offline) {
            line.textContent = "Speaks with " + custom.label + " (chatterbox) — NOT speakable right " +
              "now: " + offline + "; speech fails honestly until it is up (no substitute voice)";
            line.classList.add("bad");
          } else {
            line.textContent = "Speaks with " + custom.label + " (chatterbox)";
            line.classList.add("ok");
          }
        }
      } else if (kokoroVoices().indexOf(effective.voice) < 0) {
        line.textContent = "assigned kokoro voice “" + effective.voice + "” is not in the installed " +
          "catalog right now — speech will fall back to the kokoro default until it is";
        line.classList.add("bad");
      } else {
        line.textContent = "Speaks with " + effective.voice + " (kokoro)";
        line.classList.add("ok");
      }
      return line;
    }
    function voiceBlock(avatar) {
      const slug = headId(avatar);
      const voices = headVoice(avatar);
      const engine = settingsEngine();
      const assignedId = voices[engine] || "";
      const wrap = el("div", "gcg-voice");
      const title = el("div", "gcg-voice-title");
      title.appendChild(el("strong", null, "Voice"));
      title.appendChild(el("span", "gcg-voice-engine-note", "engine: " + (engine || "unknown") + " (Settings)"));
      wrap.appendChild(title);
      if (!engine) {
        // No server answer -> no guessed engine: assignments still exist on disk, shown read-only.
        wrap.appendChild(el("div", "gcg-voice-warn", voiceSettingsError || "speaking engine unknown"));
        Object.keys(voices).forEach(function (k) {
          if (voices[k]) wrap.appendChild(el("div", "gcg-voice-truth", k + ": " + voices[k]));
        });
        return wrap;
      }

      const sel = document.createElement("select");
      sel.className = "gcg-voice-id";
      sel.setAttribute("aria-label", "Voice for " + (avatar.name || slug));
      sel.appendChild(new Option(engine === "chatterbox"
        ? "No voice — speech fails until a clone is picked"
        : "Engine default" + (kokoroDefault() ? " (" + kokoroDefault() + ")" : ""), ""));
      if (engine === "chatterbox") {
        const inv = customVoices();
        inv.forEach(function (v) {
          let label = v.label + (v.origin_head === slug ? " — this head's own clone" : "");
          const offline = engineOffline("chatterbox");
          if (offline) label += " — not speakable right now (" + offline + ")";
          sel.appendChild(new Option(label, v.id));
        });
        if (!inv.length) {
          const none = new Option("no custom chatterbox voices exist on disk", "__none__");
          none.disabled = true;
          sel.appendChild(none);
        }
        if (assignedId && !inv.some(function (v) { return v.id === assignedId; })) {
          sel.appendChild(new Option(assignedId + " — BROKEN: voice file missing (chatterbox)", assignedId));
        }
      } else {
        const names = kokoroVoices();
        names.forEach(function (n) { sel.appendChild(new Option(n, n)); });
        if (!names.length) {
          const none = new Option(ttsCatalogError || "no kokoro voices reported (sidecar down?)", "__none__");
          none.disabled = true;
          sel.appendChild(none);
        }
        if (assignedId && names.indexOf(assignedId) < 0) {
          sel.appendChild(new Option(assignedId + " — not in the installed catalog right now (kokoro)", assignedId));
        }
      }
      sel.value = assignedId;
      sel.addEventListener("change", function () {
        if (sel.value === "__none__") return;
        assignVoice(slug, engine, sel.value, sel);
      });
      wrap.appendChild(sel);

      wrap.appendChild(voiceTruthLine(avatar, voices, engine));
      if (ttsCatalogError) wrap.appendChild(el("div", "gcg-voice-warn",
        ttsCatalogError + " — live availability unknown; assignments still save (disk-validated)"));
      return wrap;
    }
    function uploadButton(slug, kind, label, accept) {
      const wrap = el("span", "gcg-upload-wrap");
      const input = document.createElement("input");
      input.type = "file"; input.accept = accept; input.hidden = true;
      const button = el("button", "mini-btn", label);
      button.type = "button";
      button.addEventListener("click", () => input.click());
      input.addEventListener("change", async () => {
        const file = input.files && input.files[0];
        if (!file) return;
        try { await uploadHeadAsset(slug, kind, file); }
        catch (error) { notice(String(error), true); }
        finally { input.value = ""; }
      });
      wrap.appendChild(button); wrap.appendChild(input);
      return wrap;
    }
    function previewDrop(avatar) {
      const zone = el("div", "gcg-preview-drop");
      const preview = (avatar.assets && avatar.assets.preview && avatar.assets.preview.url) || avatar.preview_url || "";
      if (preview) {
        const img = document.createElement("img");
        img.alt = (avatar.name || avatar.id || "head") + " hologram preview";
        img.src = preview + (preview.indexOf("?") >= 0 ? "&" : "?") + "v=" + encodeURIComponent(opts.assetV || Date.now());
        zone.appendChild(img);
      } else {
        zone.appendChild(el("span", "gcg-preview-empty", "Drop preview image"));
      }
      const pick = document.createElement("input");
      pick.type = "file"; pick.accept = ".png,.jpg,.jpeg,.webp"; pick.hidden = true;
      const choose = el("button", "mini-btn gcg-preview-pick", "Insert preview image");
      choose.type = "button";
      choose.addEventListener("click", () => pick.click());
      async function handle(file) {
        if (!file) return;
        if (!/^image\//.test(file.type || "") && !/\.(png|jpe?g|webp)$/i.test(file.name || "")) {
          notice("preview must be PNG/JPG/WebP", true);
          return;
        }
        // A preview belongs to the HEAD, not the slot its card sits in: this overwrites the head's
        // own picture with no undo. Dropping another head's image on a slot used to erase the
        // picture of the head in that slot — choosing a slot's head is "Set as … default".
        if (preview && !window.confirm("Replace " + (avatar.name || avatar.id) + "'s own preview image? " +
            "The current picture is overwritten.\n\nTo put a different head in this slot, cancel and " +
            "press \"Set as … default\" on that head's card.")) return;
        const img = zone.querySelector("img");
        const previousSrc = img ? img.src : "";
        if (img) img.src = URL.createObjectURL(file);
        try { await uploadHeadAsset(avatar.id, "preview", file); }
        catch (error) {
          if (img) img.src = previousSrc;   // the server rejected it: show what is really stored
          notice(String(error), true);
        }
      }
      pick.addEventListener("change", () => { handle(pick.files && pick.files[0]); pick.value = ""; });
      zone.addEventListener("dragover", (event) => { event.preventDefault(); zone.classList.add("dragover"); });
      zone.addEventListener("dragleave", () => zone.classList.remove("dragover"));
      zone.addEventListener("drop", (event) => {
        event.preventDefault(); zone.classList.remove("dragover");
        handle(event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0]);
      });
      zone.appendChild(choose); zone.appendChild(pick);
      return zone;
    }
    function headCard(avatar, options) {
      options = options || {};
      const card = el("article", "holochat-avatar-card gcg-card" + (options.leading ? " gcg-leading-card" : "") + (options.placeholder ? " gcg-placeholder-card" : ""));
      card.setAttribute("data-head", headId(avatar));
      if (options.target && options.target.id) card.setAttribute("data-slot", options.target.id);
      if (avatar.placeholder) card.setAttribute("data-placeholder", "true");

      // LEFT COLUMN: dedicated square hologram portrait chamber (.gcg-preview-drop).
      card.appendChild(previewDrop(avatar));

      // RIGHT COLUMN: telemetry & controls deck (.gcg-card-body).
      const body = el("div", "gcg-card-body");
      const head = el("div", "avatar-card-head");
      const title = el("div", "avatar-title");
      if (options.target) title.appendChild(el("span", "gcg-slot-label", options.target.label || options.target.id || "Target head"));
      title.appendChild(el("strong", null, avatar.name || avatar.id || "Unnamed head"));
      title.appendChild(el("span", "avatar-id", "#" + (avatar.id || "head")));
      head.appendChild(title);

      // The selected-head FACT (the old capability-chip noise is gone): leading cards are the selected
      // heads — say which target they are selected for; spare heads show nothing.
      if (options.target) {
        const rightWrap = el("div", "avatar-head-right");
        const targets = el("div", "avatar-targets");
        targets.appendChild(selectedBadge(options.target.id));
        rightWrap.appendChild(targets);
        head.appendChild(rightWrap);
      }
      body.appendChild(head);

      const meta = el("div", "avatar-meta");
      if (avatar.created) meta.appendChild(el("span", null, "Created " + avatar.created));
      if (avatar.default_status) meta.appendChild(el("span", null, "Default " + avatar.default_status));
      if (avatar.directory) meta.appendChild(el("span", null, avatar.directory));
      body.appendChild(meta);

      // Each asset chip carries ITS action right under it (card-cleanup ruling) — labels come from
      // the server catalog, de-jargoned there: "Default head" / "Sleeping head".
      const assets = el("div", "avatar-assets gcg-asset-groups");
      [["model", ".glb,.gltf"], ["sleeping", ".glb,.gltf"]].forEach(([key, accept]) => {
        const asset = (avatar.assets || {})[key] || {};
        const group = el("div", "gcg-asset-group");
        group.appendChild(assetChip(asset));
        group.appendChild(uploadButton(avatar.id, key, "Insert " + String(asset.label || key).toLowerCase(), accept));
        assets.appendChild(group);
      });
      const previewAsset = (avatar.assets || {}).preview;
      if (previewAsset) {
        const group = el("div", "gcg-asset-group");
        group.appendChild(assetChip(previewAsset));   // its insert action lives in the drop zone above
        assets.appendChild(group);
      }
      body.appendChild(assets);

      body.appendChild(voiceBlock(avatar));   // per-head CUSTOM speaking voice (one picker + one truth line)

      const footer = el("div", "gcg-card-footer");
      const actions = el("div", "gcg-card-actions");
      if (options.swapTargets && options.swapTargets.length) {
        options.swapTargets.forEach((target) => {
          const swap = el("button", "mini-btn", "Set as " + (target.shortLabel || target.label || target.id) + " default");
          swap.type = "button";
          swap.addEventListener("click", () => swapLeadingHead(target.id, headId(avatar)));
          actions.appendChild(swap);
        });
      }
      if (options.swapWith) {
        const swap = el("button", "mini-btn", "Swap with " + (options.swapWith.shortLabel || options.swapWith.label || options.swapWith.id));
        swap.type = "button";
        swap.addEventListener("click", () => swapLeadingHead(options.target.id, options.swapWith.headId));
        actions.appendChild(swap);
      }
      footer.appendChild(actions);

      if (avatar.notes) {
        // Technical prose (topology notes etc.) lives behind a collapsed detail, off the card face.
        const details = document.createElement("details");
        details.className = "gcg-head-details";
        const summary = document.createElement("summary");
        summary.textContent = "technical details";
        details.appendChild(summary);
        details.appendChild(el("p", "avatar-notes", avatar.notes));
        footer.appendChild(details);
      }
      body.appendChild(footer);
      card.appendChild(body);
      return card;
    }
    function emptyPlaceholder(index) {
      const card = el("article", "holochat-avatar-card gcg-card gcg-placeholder-card gcg-empty-placeholder");
      card.setAttribute("data-placeholder", "true");
      const zone = el("div", "gcg-preview-drop gcg-placeholder-drop");
      zone.appendChild(el("span", "gcg-preview-empty", "Empty head slot"));
      card.appendChild(zone);
      const body = el("div", "gcg-card-body");
      const head = el("div", "avatar-card-head");
      const title = el("div", "avatar-title");
      title.appendChild(el("strong", null, "Placeholder " + index));
      title.appendChild(el("span", "avatar-id", "empty"));
      head.appendChild(title);
      body.appendChild(head);
      body.appendChild(el("p", "avatar-notes", "Awaiting avatar."));
      card.appendChild(body);
      return card;
    }
    function render() {
      deck.textContent = ""; deck.className = "holo-deck gcg-gallery";
      const toolbar = el("div", "gallery-v2-toolbar gcg-toolbar");
      toolbar.appendChild(el("span", "gal-v2-status", ""));
      const statusSpan = toolbar.querySelector(".gal-v2-status");
      statusSpan.id = "gcg-status";
      statusSpan.textContent = lastNotice.message;                 // survive the rebuild (see notice())
      statusSpan.className = "gal-v2-status" + (lastNotice.bad ? " bad" : "");
      const refreshBtn = el("button", "btn", "Refresh");
      refreshBtn.type = "button"; refreshBtn.addEventListener("click", refresh);
      toolbar.appendChild(refreshBtn);
      // The other half of the seam (design contract 4's mirror): the ENGINE lives in Settings and
      // the pickers below FOLLOW it — say so here, and link the page that owns the engine.
      const se = settingsEngine();
      const rule = el("span", "gcg-voice-rule");
      rule.appendChild(document.createTextNode(se
        ? "Engine: " + se + " (chosen in Settings or the Station) — each head picks ONE voice of that engine below; " +
          (se === "chatterbox" ? "no pick = no voice (Chatterbox has no default). " : "no pick = the engine default. ")
        : (voiceSettingsError || "speaking engine unknown") + " "));
      const settingsLink = el("a", "gcg-voice-link", "Settings → HologramChat");
      settingsLink.href = "/settings";
      rule.appendChild(settingsLink);
      toolbar.appendChild(rule);
      deck.appendChild(toolbar);
      // heads the server could not read (corrupt head.json …) are named, not silently dropped
      const loadErrors = Array.isArray(catalog.errors) ? catalog.errors.filter(Boolean) : [];
      if (loadErrors.length) {
        const banner = el("div", "gal-v2-load-error gcg-head-errors");
        banner.appendChild(el("strong", null, loadErrors.length + " head" + (loadErrors.length > 1 ? "s" : "") + " could not be read"));
        loadErrors.forEach((e) => banner.appendChild(el("div", null, (e.id ? e.id + ": " : "") + (e.error || "unreadable"))));
        deck.appendChild(banner);
      }

      const heads = (catalog.heads || []).filter((avatar) => avatar && avatar.id);
      const slots = targetSlots();
      const leadingMap = normalizedLeadingMap(heads);
      const assigned = new Set(Object.values(leadingMap).filter(Boolean));

      const section = el("section", "holochat-avatar-section gcg-avatar-section");
      const sectionHead = el("div", "holochat-avatar-head");
      sectionHead.appendChild(el("h2", null, "Leading Heads"));
      sectionHead.appendChild(el("span", "avatar-section-targets", "left CLI/coding-agent · right Local-LLM"));
      section.appendChild(sectionHead);
      const grid = el("div", "holochat-avatar-grid gcg-avatar-grid gcg-leading-grid");
      if (!heads.length) {
        grid.appendChild(el("div", "holochat-avatar-empty", "No HologramChat avatar heads found."));
      } else {
        slots.forEach((target) => {
          const avatar = headById(heads, leadingMap[target.id]);
          if (!avatar) {                               // no free head for this slot: say so plainly
            const saved = (catalog.assignments || {})[target.id] || "";
            const bad = loadErrors.find((e) => e && e.id === saved);
            const card = el("article", "holochat-avatar-card gcg-card gcg-leading-card gcg-empty-placeholder");
            card.setAttribute("data-placeholder", "true");
            if (target.id) card.setAttribute("data-slot", target.id);
            const zone = el("div", "gcg-preview-drop gcg-placeholder-drop");
            zone.appendChild(el("span", "gcg-preview-empty", "Empty head slot"));
            card.appendChild(zone);
            const body = el("div", "gcg-card-body");
            const head = el("div", "avatar-card-head");
            const title = el("div", "avatar-title");
            title.appendChild(el("span", "gcg-slot-label", target.label || target.id));
            title.appendChild(el("strong", null, target.label || target.id));
            head.appendChild(title);
            body.appendChild(head);
            // Name the problem plainly; the desktop heads read the same saved assignment.
            body.appendChild(el("p", "avatar-notes", bad
              ? "Its head " + saved + " could not be read: " + (bad.error || "unreadable") +
                ". Fix that folder or pick another head under Swap Placeholders."
              : "No head of its own — add one under Swap Placeholders."));
            card.appendChild(body);
            grid.appendChild(card);
            return;
          }
          const other = slots.find((slot) => slot.id !== target.id);
          const otherHeadId = other ? leadingMap[other.id] : "";
          const shortLabel = target.id === "cli" ? "CLI" : (target.id === "local_llm" ? "Local-LLM" : target.label);
          const otherShortLabel = other && other.id === "cli" ? "CLI" : (other && other.id === "local_llm" ? "Local-LLM" : (other && other.label));
          grid.appendChild(headCard(avatar, {
            leading: true,
            target: Object.assign({}, target, { shortLabel: shortLabel }),
            swapWith: other && otherHeadId ? Object.assign({}, other, { shortLabel: otherShortLabel, headId: otherHeadId }) : null
          }));
        });
      }
      section.appendChild(grid); deck.appendChild(section);

      const placeholderSection = el("section", "holochat-avatar-section gcg-avatar-section");
      const placeholderHead = el("div", "holochat-avatar-head");
      placeholderHead.appendChild(el("h2", null, "Swap Placeholders"));
      placeholderHead.appendChild(el("span", "avatar-section-targets", "upload assets here, then press a target default button"));
      placeholderSection.appendChild(placeholderHead);
      const placeholderGrid = el("div", "holochat-avatar-grid gcg-avatar-grid gcg-placeholder-grid");
      // real heads first: a head just swapped out must not land behind the empty placeholder slots
      const spareHeads = heads.filter((avatar) => !assigned.has(headId(avatar)))
        .sort((a, b) => Number(!!a.placeholder) - Number(!!b.placeholder));
      if (spareHeads.length) {
        const swapTargets = slots.map((slot) => Object.assign({}, slot, {
          shortLabel: slot.id === "cli" ? "CLI" : (slot.id === "local_llm" ? "Local-LLM" : slot.label)
        }));
        spareHeads.forEach((avatar) => placeholderGrid.appendChild(headCard(avatar, { placeholder: true, swapTargets: swapTargets })));
      } else {
        placeholderGrid.appendChild(emptyPlaceholder(1));
        placeholderGrid.appendChild(emptyPlaceholder(2));
      }
      placeholderSection.appendChild(placeholderGrid); deck.appendChild(placeholderSection);
      const count = document.getElementById("gcg-head-count");
      if (count) count.textContent = heads.length;
    }
    // Settings, the Station and the gallery share ONE store (the server's voice settings, head.json
    // on the server): a change made in either Settings surface re-renders this page within ~5 s (and
    // at once when the tab regains focus), so the surfaces can never show different stories.
    window.addEventListener("focus", pollVoiceSettings);
    document.addEventListener("visibilitychange", pollVoiceSettings);
    awaitedEvery(pollVoiceSettings, 5000);
    refresh();
  }

  // -------------------------------------------------------------- theme / colors
  // Per-state colors are CSS variables; the operator can override them from a header
  // panel. Overrides live in the BROWSER (localStorage) — the server writes nothing,
  // so the read-only invariant is untouched. Applied by setting the vars on :root.
  const THEME_KEY = "obs.theme.v1";
  const THEME_VARS = [
    { v: "--ask",    label: "Asking (needs you)" },
    { v: "--proc",   label: "Working" },
    { v: "--wait",   label: "Thinking" },
    { v: "--idle",   label: "Idle" },
    { v: "--accent", label: "Accent / selection" },
  ];
  // The "styles table": named presets the operator can pick. Each maps a var->color;
  // an empty object means "use the built-in defaults".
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

    // presets row ("styles table")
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

    // per-color rows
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

  // -------------------------------------------------------------- Closed page (list + views)
  // Live-style layout for the archive: the CLOSED PANE SESSIONS list on the left — the
  // recordings registry's `open:false` rows (a pane that was closed), newest first — and
  // the selected session's four read-only views in the middle: 💬 Conversation and ≡ All
  // (the /api/session_log transcript filter pair — tools hidden / tools shown — byte-
  // identical to that lane's existing output) plus 🔧 Tool calls / 📝 Code (the two
  // validated per-session stores, via /api/closed/session_history). All read-only.
  function startClosed() {
    wireRestartButtons();
    const listEl = document.getElementById("closed-list");
    const body = document.getElementById("closed-body");
    const titleEl = document.getElementById("closed-title");
    const metaEl = document.getElementById("closed-meta");
    const segs = Array.prototype.slice.call(document.querySelectorAll("#cx-filter .seg"));
    let allRows = [];            // EVERY closed recording row, newest first (the unfiltered truth)
    let rows = [];               // the rows the FILTER currently admits — what the list renders
    let selId = null;

    // Lazy list paging: ~50 rows per batch, the next batch loads on scroll — never a
    // 4,686-row DOM dump. `shown` counts how many rows are currently rendered.
    const PAGE = 50;
    let shown = PAGE;
    let listRendered = false;   // the first refresh ALWAYS renders (even an empty list —
                                // else "loading…" would hang where "no closed sessions" belongs)

    // DD/MM HH:MM local — the recordings registry's unix-second stamps, for list rows.
    function fmtDayTime(ts) {
      const d = new Date((ts || 0) * 1000);
      if (isNaN(d.getTime())) return "";
      const p = (n) => String(n).padStart(2, "0");
      return p(d.getDate()) + "/" + p(d.getMonth() + 1) + " " + p(d.getHours()) + ":" + p(d.getMinutes());
    }

    function cwdTail(cwd) {
      const parts = String(cwd || "").split("/").filter(Boolean);
      return parts.length ? parts[parts.length - 1] : "";
    }

    // ---- PART 3 + 4: the FILTER layer (agent chips + search) ------------------------------
    // A row's BUCKET is its agent kind. The chips are a MULTI-SELECT over those buckets, drawn
    // from the ONE module-scope AGENT_KINDS list (never a second copy) so no runtime can end up
    // unfilterable. The DEFAULT is "no chip selected" = every bucket.
    //
    // PART 4 — there is no shells bucket any more. Shell / python / non-agent panes never enter
    // `allRows` at all (see `isShellRow` + `refresh`), so P3's "shells" chip, its hidden-count
    // note and its one-click "show" are gone with them: the operator never wants those rows on
    // this list. Nothing is deleted by hiding them — a genuine shell stays listed and replayable
    // on the 📹 Pane Recordings tab.
    const FILTER_KEY = "obs.closed.filter";
    let filterKinds = new Set();     // empty = every agent bucket
    let searchText = "";
    (function loadFilterPref() {
      try {
        const saved = JSON.parse(localStorage.getItem(FILTER_KEY) || "null");
        const kinds = (saved && saved.kinds) || [];
        // only known buckets survive a reload — a stale/hand-edited pref (P3's saved shells
        // pseudo-bucket included) can never hide everything
        kinds.forEach((k) => {
          if (AGENT_KINDS.indexOf(k) >= 0) filterKinds.add(k);
        });
      } catch (e) { /* no pref → the default: every agent bucket */ }
    })();
    function saveFilterPref() {
      try {
        localStorage.setItem(FILTER_KEY, JSON.stringify({ kinds: Array.prototype.slice.call(filterKinds) }));
      } catch (e) {}
    }

    // PART 4: a SHELL row never reaches this page. "Shell" is the page's own bucket rule —
    // anything whose kind is not a KNOWN agent (shell / bash / python / an unrecognised runtime)
    // — i.e. exactly the set P3's shells chip covered, so nothing that was visible under P3's
    // default vanishes; only the way back to the hidden ones does. It is a LIST rule, never a
    // delete rule: the recorder's own probe fingerprint decides what is ever deleted, and a
    // genuine shell recording is never taken by it.
    function isShellRow(rec) {
      return AGENT_KINDS.indexOf(String((rec && rec.kind) || "").toLowerCase()) < 0;
    }

    function rowBucket(rec) {
      return String((rec && rec.kind) || "").toLowerCase();
    }

    // What a row DISPLAYS — the same string buildRow shows — so search matches what the eye reads
    // (the saved name, else the topic, else the registry label / cwd tail), plus the sid a
    // deep-link names.
    function rowText(rec) {
      const info = topicInfo.get(rec.sid) || null;
      const name = ((info && info.name) || "").trim();
      const topic = ((info && info.topic) || "").trim();
      return [name, topic, rec.label, cwdTail(rec.cwd), rec.sid]
        .filter(Boolean).join(" ").toLowerCase();
    }

    function chipsActive() { return filterKinds.size > 0; }
    function filterActive() { return chipsActive() || !!searchText; }

    function passesChips(rec) {
      if (!chipsActive()) return true;   // the default: every agent bucket (shells aren't here)
      return filterKinds.has(rowBucket(rec));
    }

    function passesSearch(rec) {
      return !searchText || rowText(rec).indexOf(searchText) >= 0;
    }

    // A row's TOPIC/NAME only exists once its batch has landed, and batches are fetched for the
    // rows the list DREW — so a search typed before scrolling would silently miss every row past
    // the first page (it would still match their registry label / cwd tail / sid, which is worse:
    // a partial hit reads like a complete one).
    //
    // So a search labels the COMPLETE set the chips admit — no cap. There WAS a 300-row cap here,
    // stated in the note; the auditor was right that a search "over topic/custom names" which
    // quietly omits older rows is the very failure the note was apologising for. Coverage comes
    // from the queue above (one request in flight, newest first, so the visible rows land first)
    // and honesty from `topicsOutstanding()`, which keeps the note saying it is not done yet.
    function ensureSearchLabels() {
      if (!searchText) return;
      ensureTopics(allRows.filter(passesChips).map((rec) => rec.sid));
    }

    // The CURRENT filter result — the one definition every consumer shares: the list renders it,
    // the note counts it, and 🧹 bulk cleanup deletes out of it (never its own re-derivation).
    function filteredRows() {
      return allRows.filter((rec) => passesChips(rec) && passesSearch(rec));
    }

    const chipsEl = document.getElementById("cs-chips");
    const searchEl = document.getElementById("cs-search");
    const noteEl = document.getElementById("cs-filter-note");

    function syncChips() {
      if (!chipsEl) return;
      Array.prototype.slice.call(chipsEl.querySelectorAll(".cs-fchip")).forEach((b) => {
        const on = filterKinds.has(b.dataset.bucket);
        b.classList.toggle("on", on);
        b.setAttribute("aria-pressed", String(on));
      });
    }

    function buildChips() {
      if (!chipsEl) return;
      chipsEl.textContent = "";
      // Every chip is an AGENT chip now (part 4 dropped the neutral "shells" one), so a chip's
      // bucket, its label and its palette hook are all the same one kind.
      const make = (kind) => {
        const b = el("button", "cs-fchip", kind);
        b.type = "button";
        b.dataset.bucket = kind;
        b.dataset.agent = kind;                  // the SAME palette hook the row chips use
        b.title = "show only " + kind + " sessions";
        b.addEventListener("click", () => {
          if (filterKinds.has(kind)) filterKinds.delete(kind); else filterKinds.add(kind);
          saveFilterPref();
          syncChips();
          applyFilter(true);
        });
        chipsEl.appendChild(b);
      };
      AGENT_KINDS.forEach((k) => make(k));
      syncChips();
    }

    function renderFilterNote() {
      if (!noteEl) return;
      noteEl.textContent = "";
      const total = allRows.length;
      const shownCount = rows.length;
      const bits = [];
      if (filterActive()) bits.push(shownCount + " of " + total);
      // while a search is still reading topics, SAY so — an incomplete result must never look
      // like a complete one
      const waiting = searchText ? topicsOutstanding() : 0;
      if (waiting) bits.push("still reading " + waiting + " more session"
                             + (waiting === 1 ? "" : "s") + "…");
      if (bits.length) noteEl.appendChild(document.createTextNode(bits.join(" · ")));
    }

    // Re-derive the visible list from the filter. A filter CHANGE restarts paging (the old `shown`
    // counted a different result set); the 30 s poll refreshes in place and keeps it.
    function applyFilter(resetPaging) {
      ensureSearchLabels();          // a search must see every row's topic, not just this page's
      rows = filteredRows();
      if (resetPaging) shown = PAGE;
      if (shown > rows.length) shown = Math.max(PAGE, Math.min(shown, rows.length || PAGE));
      renderList();
      renderFilterNote();
      syncBulkControls();
    }

    if (searchEl) {
      searchEl.addEventListener("input", () => {
        searchText = searchEl.value.trim().toLowerCase();
        applyFilter(true);
      });
    }
    buildChips();

    // ---- date GROUP headers: "Today" / "Yesterday" / "DD/MM". Rows arrive newest-first, so a
    // header is emitted whenever the day changes walking down the list (newest group first,
    // newest row first inside it).
    function rowStamp(rec) { return (rec && (rec.started_at || rec.first_seen)) || 0; }
    function dayKey(ts) {
      const d = new Date((ts || 0) * 1000);
      if (isNaN(d.getTime())) return "?";
      return d.getFullYear() + "-" + (d.getMonth() + 1) + "-" + d.getDate();
    }
    function groupLabel(ts) {
      const key = dayKey(ts);
      const today = new Date();
      if (key === dayKey(today.getTime() / 1000)) return "Today";
      // yesterday by CALENDAR arithmetic, not now-86400: on a DST-shift night the subtraction
      // lands on the wrong calendar day, which would mislabel rows near midnight twice a year.
      const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
      if (key === dayKey(yesterday.getTime() / 1000)) return "Yesterday";
      const d = new Date((ts || 0) * 1000);
      if (isNaN(d.getTime())) return "unknown date";
      const p = (n) => String(n).padStart(2, "0");
      return p(d.getDate()) + "/" + p(d.getMonth() + 1);
    }

    // ---- the row AVATAR: the gallery's LOCKED·FINISHED PHOTO for the session's agent kind, as a
    // small static <img> — no video, no live renderer. The urls come from the gallery's own
    // per-agent resolver (/api/gallery/finished_photos), never from a second asset table here.
    // Density is a local display preference with exactly TWO choices (persisted like the live
    // page's avatar-size pref): Hidden | Mini, default Mini.
    const avatarSizes = ["mini", "hidden"];
    const avatarSizeEl = document.getElementById("closed-avatar-size");
    let avatarSize = (function () {
      try {
        const saved = localStorage.getItem("obs.closed.avatarSize") || "mini";
        return avatarSizes.indexOf(saved) >= 0 ? saved : "mini";
      } catch (e) { return "mini"; }
    })();
    function applyAvatarSize(value, persist) {
      avatarSize = avatarSizes.indexOf(value) >= 0 ? value : "mini";
      if (listEl) listEl.dataset.avatarSize = avatarSize;
      if (avatarSizeEl) avatarSizeEl.value = avatarSize;
      if (persist) {
        try { localStorage.setItem("obs.closed.avatarSize", avatarSize); } catch (e) {}
      }
    }
    applyAvatarSize(avatarSize, false);
    if (avatarSizeEl) avatarSizeEl.addEventListener("change", () => {
      applyAvatarSize(avatarSizeEl.value, true);
    });

    let finishedPhotos = {};    // agent kind -> finished photo url ("" = none for that kind)
    function loadFinishedPhotos() {
      return fetch("/api/gallery/finished_photos", { cache: "no-store" })
        .then((r) => r.json())
        .then((d) => {
          const src = (d && d.photos) || {};
          const next = {};
          Object.keys(src).forEach((k) => { next[k] = (src[k] && src[k].photo_url) || ""; });
          finishedPhotos = next;
          renderList();          // rows drawn before this landed now get their thumbnails
        })
        .catch(() => { /* no photos → every row keeps its neutral placeholder */ });
    }

    function buildAvatar(rec) {
      const kind = String(rec.kind || "").toLowerCase();
      const url = finishedPhotos[kind] || "";
      const box = el("div", "cs-avatar" + (url ? "" : " empty"));
      const img = document.createElement("img");
      img.className = "av-img";
      img.alt = url ? (kind + " (finished)") : "";
      img.loading = "lazy";
      // a photo that 404s must never leave a broken-image icon in the row
      img.addEventListener("error", () => box.classList.add("empty"));
      if (url) img.src = url;
      box.appendChild(img);
      box.appendChild(el("span", "cs-avatar-fallback", "🤖"));
      box.title = url ? (kind + " — finished pose") : "no gallery photo for " + (kind || "this kind");
      return box;
    }

    // ---- the row TOPIC (+ the operator NAME and the chat ids the ✎/✕ act on), batched over the
    // rows actually rendered: GET /api/closed/session_topics?sids=… . Cached per sid; a sid the
    // feed knows nothing about is cached EMPTY so it is never re-asked in a render loop.
    const topicInfo = new Map();     // sid -> {topic, topic_source, name, primary_chat_id, chat_ids}
    const topicPending = new Set();  // sids currently in flight
    const rowErrors = new Map();     // sid -> last action error, shown under the row
    const TOPIC_BATCH = 50;

    function setRowError(sid, msg) {
      if (msg) rowErrors.set(sid, msg); else rowErrors.delete(sid);
      renderList();
    }

    // A landed row-meta batch re-renders the list AND — while 🧹 is open — the armed count, which
    // is derived from exactly that meta (chat_ids). Without this the count would sit at
    // "reading N more…" until the next unrelated render.
    function rowMetaLanded() {
      // a landed batch can CHANGE the search RESULT (the topic it just supplied may match), so
      // re-derive the filter rather than only re-painting the rows it already chose
      if (searchText) applyFilter(false); else renderList();
      if (bulkOpen) renderBulkArm();
    }

    // Batches are queued and drained ONE AT A TIME. A page of rows is a single batch either way,
    // but a SEARCH asks for every row the chips admit (see ensureSearchLabels) — on a 4,600-row
    // archive that is ~92 batches, and firing them at once would put the whole archive's worth of
    // head-reads on the server in one breath. Serial keeps it to one request in flight, and since
    // sids are enqueued newest-first the rows on screen are labelled first regardless.
    const topicQueue = [];
    let topicDraining = false;

    function ensureTopics(sids) {
      const need = sids.filter((s) => s && !topicInfo.has(s) && !topicPending.has(s));
      if (!need.length) return;
      need.forEach((s) => { topicPending.add(s); topicQueue.push(s); });
      drainTopics();
    }

    function drainTopics() {
      if (topicDraining || !topicQueue.length) return;
      topicDraining = true;
      const batch = topicQueue.splice(0, TOPIC_BATCH);
      const next = () => { topicDraining = false; drainTopics(); };
      fetch("/api/closed/session_topics?sids=" + encodeURIComponent(batch.join(",")),
            { cache: "no-store" })
        .then((r) => r.json())
        .then((d) => {
          const got = (d && d.sessions) || {};
          batch.forEach((s) => {
            topicPending.delete(s);
            topicInfo.set(s, got[s] || { topic: "", topic_source: "none", name: "",
                                        primary_chat_id: "", chat_ids: [], has_store: false });
          });
          rowMetaLanded();
        })
        .catch(() => {
          // a failed batch is simply left UNKNOWN (never cached empty) — the next render retries
          batch.forEach((s) => topicPending.delete(s));
        })
        .then(next, next);
    }

    //: how many rows are still waiting to be labelled — the honest "not finished yet" signal a
    //: search shows instead of quietly returning an incomplete result set.
    function topicsOutstanding() { return topicQueue.length + (topicDraining ? 1 : 0); }

    function refetchTopics(sids) {
      sids.forEach((s) => { topicInfo.delete(s); topicPending.delete(s); });
      ensureTopics(sids);
      refetchCounts(sids);
    }

    // ---- PART 3: the row's store BADGES (`💬 N · 🔧 N · 📝 N`), lazy-loaded with the SAME row
    // batch the topics feed uses. Its own endpoint because counting SCANS the store files while
    // the topic feed only head-reads them: the row labels must never wait on the badges.
    const countInfo = new Map();     // sid -> {chat, tool, code}
    const countPending = new Set();

    function ensureCounts(sids) {
      const need = sids.filter((s) => s && !countInfo.has(s) && !countPending.has(s));
      if (!need.length) return;
      for (let i = 0; i < need.length; i += TOPIC_BATCH) {
        const batch = need.slice(i, i + TOPIC_BATCH);
        batch.forEach((s) => countPending.add(s));
        fetch("/api/closed/session_counts?sids=" + encodeURIComponent(batch.join(",")),
              { cache: "no-store" })
          .then((r) => r.json())
          .then((d) => {
            const got = (d && d.sessions) || {};
            batch.forEach((s) => {
              countPending.delete(s);
              countInfo.set(s, got[s] || { chat: 0, tool: 0, code: 0 });
            });
            renderList();
          })
          .catch(() => {
            // a failed batch stays UNKNOWN (never cached zero — a zero badge is a CLAIM)
            batch.forEach((s) => countPending.delete(s));
          });
      }
    }

    function refetchCounts(sids) {
      sids.forEach((s) => { countInfo.delete(s); countPending.delete(s); });
      ensureCounts(sids);
    }

    // ---- TRAIN-MODULE: 🗄 CLOSED SESSION HISTORY — the right panel's two store views over
    // GET /api/closed/session_history/{id}?kind=tool|code (the old per-row "history ▸"
    // expander, promoted to the one big reading surface). The no-kind meta and every fetched
    // view are cached PER SELECTION (switching segments re-fetches nothing already loaded);
    // selecting another session clears the cache.
    let csCache = null;          // {sid, meta: "pending"|meta, views: {view: "pending"|data}}
    const csStoreKinds = ["tool", "code"];   // the meta-gated store segments

    function csRenderEntries(container, kind, data) {
      // Render EXACTLY what the endpoint returned — the stores are the validated truth;
      // never re-parse or "clean" their content client-side.
      container.textContent = "";
      const entries = (data && data.entries) || [];
      if (!entries.length) {
        container.appendChild(el("div", "cs-hist-empty", "(no entries)"));
        return;
      }
      entries.forEach((e) => {
        const row = el("div", "cs-hist-entry");
        if (kind === "tool") {
          // one row per call: ts · tool · target · status (wraps, never truncated)
          if (e.ts) row.appendChild(el("span", "cs-hist-when", e.ts + " "));
          row.appendChild(el("span", "cs-hist-role", (e.tool || "?") + " "));
          row.appendChild(el("span", null, [e.target, e.status].filter(Boolean).join("  ")));
        } else if (kind === "chat") {
          // a stored chat turn: `when — role` then the body, verbatim (same renderer 🔧/📝 use)
          const head = [e.when, e.role].filter(Boolean).join(" — ");
          if (head) row.appendChild(el("div", "cs-hist-role", head));
          if (e.text) row.appendChild(el("pre", "cs-hist-body", e.text));
          const delivery = e.delivery || {};
          if (delivery.state === "failed") {
            row.appendChild(el("div", "cs-hist-delivery failed",
              "delivery failed: the CLI did not accept this submitted turn"));
          } else if (delivery.state === "accepted_late") {
            row.appendChild(el("div", "cs-hist-delivery accepted_late",
              "delivery accepted late: provider transcript confirmed this turn"));
          }
        } else {
          row.appendChild(el("div", "cs-hist-role", e.heading || ""));
          if (e.body) row.appendChild(el("pre", "cs-hist-body", e.body));
        }
        container.appendChild(row);
      });
      if (data && data.truncated) {
        container.appendChild(el("div", "cs-hist-empty",
          "showing last " + entries.length + " of more — truncated at " + data.tail_limit));
      }
    }

    function activeTx() {
      const on = segs.find((b) => b.classList.contains("on"));
      return on ? on.getAttribute("data-tx") : "chat";
    }

    function setActive(tx) {
      segs.forEach((b) => b.classList.toggle("on", b.getAttribute("data-tx") === tx));
    }

    function segEnabled(tx) {
      const meta = csCache && csCache.meta;
      // ⎘ compacted only EXISTS when the selected session's primary chat has a saved sidecar
      // (the same gate the live page's "Inject compacted" uses).
      if (tx === "compacted") return !!(meta && meta !== "pending" && meta.has_compacted);
      // 💬 Conversation and ≡ All are the transcript-filter pair (never store-gated);
      // only 🔧/📝 are gated by the meta's kind flags.
      if (csStoreKinds.indexOf(tx) < 0) return true;
      return !!(meta && meta !== "pending" && meta.kinds && meta.kinds[tx]);
    }

    // Grey + tooltip for kinds whose meta flag is false — never show an empty panel
    // as if the store failed. While the meta call is pending nothing is disabled yet.
    function syncSegStates() {
      const pending = !csCache || csCache.meta === "pending";
      segs.forEach((b) => {
        const tx = b.getAttribute("data-tx");
        if (tx === "compacted") {
          // no sidecar = no sub-view at all (hidden, not greyed): it is a thing that was made,
          // not a store that happens to be empty
          b.hidden = pending || !segEnabled(tx);
          b.disabled = b.hidden;
          b.title = "the saved Local-LLM summary of this session";
          return;
        }
        const off = !pending && csStoreKinds.indexOf(tx) >= 0 && !segEnabled(tx);
        b.classList.toggle("off", off);
        b.disabled = off;
        b.title = off ? "no " + tx + " history" : "";
      });
      // The active segment is always an enabled one: 💬 first, then 🔧/📝, else ≡ All —
      // a session with no history keeps today's view (the screen replay) with the store
      // segments disabled.
      if (!pending && !segEnabled(activeTx())) {
        const first = ["chat", "tool", "code", "all"].find((tx) => segEnabled(tx));
        if (first) setActive(first);
      }
    }

    function renderView() {
      if (!body || !csCache) return;
      // BEFORE the pending gate: while a selection is loading the actions must go dead, or ⬇ would
      // still be offering the PREVIOUS session's kinds against the new sid.
      syncViewActions();
      if (csCache.meta === "pending") { body.textContent = "loading session…"; return; }
      syncSegStates();
      syncViewActions();
      const tx = activeTx();
      if (tx === "all") { loadTranscriptView("1"); return; }
      if (tx === "chat") { loadTranscriptView("0"); return; }
      if (tx === "compacted") { loadCompactedView(); return; }
      loadKindView(tx);
    }

    // ``tx`` is the segment this render belongs to — usually the kind itself, but 💬 also renders
    // the ``chat`` store (step 7 below), where the segment is "chat" and the cache key is its own.
    function loadKindView(kind, cacheKey, tx) {
      const key = cacheKey || kind;
      const seg = tx || kind;
      const wantId = csCache.sid;
      const cached = csCache.views[key];
      if (cached && cached !== "pending") { csRenderEntries(body, kind, cached); return; }
      if (cached !== "pending") {
        csCache.views[key] = "pending";
        fetch("/api/closed/session_history/" + encodeURIComponent(wantId) + "?kind=" + encodeURIComponent(kind))
          .then((r) => r.json().then((d) => ({ ok: r.ok, d: d })))
          .then((res) => {
            if (!csCache || csCache.sid !== wantId) return;   // selection moved on
            csCache.views[key] = (res.ok && res.d && res.d.ok !== false) ? res.d : { entries: [] };
            if (activeTx() === seg) csRenderEntries(body, kind, csCache.views[key]);
          })
          .catch(() => {
            if (!csCache || csCache.sid !== wantId) return;
            csCache.views[key] = { entries: [] };
            if (activeTx() === seg) csRenderEntries(body, kind, csCache.views[key]);
          });
      }
      body.textContent = "loading " + kind + "…";
    }

    // ---- PART 3: the ⎘ compacted sub-view — the saved `_compacted` sidecar rendered here. This
    // page only CREATES (✦ Compact) and VIEWS summaries; injecting one into a pane stays the live
    // page's job, so nothing here sends anything anywhere.
    function loadCompactedView() {
      const meta = csCache.meta;
      const chatId = (meta && meta.primary_chat_id) || "";
      if (!chatId) { body.textContent = "(no chat to summarise)"; return; }
      const wantId = csCache.sid;
      const cached = csCache.views.compacted;
      if (cached && cached !== "pending") { body.textContent = cached; return; }
      if (cached !== "pending") {
        csCache.views.compacted = "pending";
        fetch("/api/chat_history/" + encodeURIComponent(chatId) + "/compacted", { cache: "no-store" })
          .then((r) => r.json().then((d) => ({ ok: r.ok, d: d })))
          .then((res) => {
            if (!csCache || csCache.sid !== wantId) return;
            csCache.views.compacted = (res.ok && res.d && res.d.text)
              ? res.d.text : "(no saved compaction)";
            if (activeTx() === "compacted") body.textContent = csCache.views.compacted;
          })
          .catch(() => {
            if (!csCache || csCache.sid !== wantId) return;
            csCache.views.compacted = "(could not read the saved compaction)";
            if (activeTx() === "compacted") body.textContent = csCache.views.compacted;
          });
      }
      body.textContent = "loading summary…";
    }

    function transcriptLinesWithDelivery(lines, turns) {
      const source = Array.isArray(lines) ? lines : [];
      const stamps = Array.isArray(turns) ? turns : [];
      const before = new Map();
      stamps.forEach((turn, idx) => {
        if (!turn || turn.role !== "user" || !turn.delivery) return;
        const state = String(turn.delivery.state || "");
        const text = state === "failed"
          ? "delivery failed: the CLI did not accept this submitted turn"
          : state === "accepted_late"
            ? "delivery accepted late: provider transcript confirmed this turn" : "";
        if (!text) return;
        const next = stamps[idx + 1];
        const end = next && typeof next.i === "number" ? next.i : source.length;
        before.set(end, "⚠ " + text);
      });
      if (!before.size) return source.slice();
      const out = [];
      for (let i = 0; i <= source.length; i += 1) {
        if (before.has(i)) out.push(before.get(i));
        if (i < source.length) out.push(source[i]);
      }
      return out;
    }

    function renderAllLines(lines) {
      body.textContent = (lines && lines.length)
        ? lines.join("\n")
        : "(no recording replay for this session)";
    }

    // ---- PART 3, step 7: 💬 serves the VALIDATED chat store for an ENGINE-DRIVEN pane ---------
    // A closed pane whose agent transcript can no longer be resolved makes /api/session_log fall
    // back to the raw RECORDING REPLAY, and the clean-.md substitution that would have rescued it
    // is (deliberately, api/recordings.py `_conversation_for_recording`) SEND-BOX gated. A crew /
    // train role pane is typed by the engine, never by the send box, so it fails that gate and 💬
    // renders minutes of spinner/repaint garble even though a validated chat store exists.
    //
    // So, for 💬 ONLY, and only when all three hold:
    //   * the session meta says `kinds.chat` — there IS a validated store to serve;
    //   * the session is NOT send-box driven — a genuine send-box .md keeps today's lane, which
    //     stays byte-identical (this is the same distinction recordings.py already gates on);
    //   * the lane's OWN honest source tag says it served a replay fallback rather than a
    //     transcript (`pty`/`recorded-raw`/`capture`/`none` — see /api/session_log's docstring),
    // 💬 re-loads `?kind=chat` through the SAME csRenderEntries renderer 🔧/📝 use.
    // ≡ All is never routed: it is ALWAYS the faithful raw replay. This is view routing only —
    // no store is written and no endpoint's gate is touched.
    const CS_REPLAY_SOURCES = ["pty", "recorded-raw", "capture", "none"];

    function chatStoreEligible() {
      const meta = csCache && csCache.meta;
      if (!meta || meta === "pending") return false;
      if (!(meta.kinds && meta.kinds.chat)) return false;   // nothing validated to serve
      return !meta.sendbox;                                 // send-box chat → today's lane, untouched
    }

    function loadTranscriptView(tools) {
      // 💬 Conversation (tools=0) and ≡ All (tools=1) are the TRANSCRIPT filter pair —
      // the same /api/session_log lane the live page's history view reads, rendered as
      // the lane's exact joined lines (never re-parsed or cleaned client-side).
      const wantId = csCache.sid;
      const key = tools === "1" ? "all" : "chat";
      if (key === "chat" && csCache.chatFromStore) {        // already routed to the store
        loadKindView("chat", "chat_store", "chat");
        return;
      }
      const cached = csCache.views[key];
      if (cached && cached !== "pending") { renderAllLines(cached); return; }
      if (cached !== "pending") {
        csCache.views[key] = "pending";
        fetch("/api/session_log/" + encodeURIComponent(wantId) + "?tail=4000&tools=" + tools, { cache: "no-store" })
          .then((r) => r.json().then((d) => ({ ok: r.ok, d: d })))
          .then((res) => {
            if (!csCache || csCache.sid !== wantId) return;   // selection moved on
            const data = (res.ok && res.d) ? res.d : {};
            if (key === "chat" && chatStoreEligible()
                && CS_REPLAY_SOURCES.indexOf(String(data.source || "none")) >= 0) {
              // the ROUTING FLAG is deliberately not a `views` slot: `views.chat_store` is
              // loadKindView's cache for the store payload, and a flag parked there would be
              // served back as if it were the fetched entries (an empty view, every time).
              csCache.chatFromStore = true;
              csCache.views.chat = null;                      // this lane is not what 💬 shows
              if (activeTx() === "chat") loadKindView("chat", "chat_store", "chat");
              return;
            }
            csCache.views[key] = transcriptLinesWithDelivery(data.lines || [], data.turns || []);
            if (activeTx() === key) renderAllLines(csCache.views[key]);
          })
          .catch(() => {
            if (!csCache || csCache.sid !== wantId) return;
            csCache.views[key] = [];
            if (activeTx() === key) renderAllLines([]);
          });
      }
      body.textContent = "loading transcript…";
    }

    // ---- PART 3: the right panel's EXPORT / SUMMARISE strip -------------------------------
    // ⎘ copies the RENDERED view's text (what the eye is reading, whichever view that is).
    // ⬇ downloads the RAW store file behind the shown kind — the thin read-only streamer, so the
    //   file that lands on disk is the one the store wrote, not a re-serialisation of this view.
    //   ≡ All and ⎘ compacted have no single store file behind them, so ⬇ is disabled there and
    //   says why.
    // ✦ Compact summarises the session via the LOCAL LLM into the same `_compacted` sidecar the
    //   live page writes — same endpoint, same naming, one compaction path. Gated exactly as the
    //   live page gates it (a Local LLM loaded on /lab) with that page's tooltip verbatim.
    const copyBtn = document.getElementById("cs-copy");
    const dlBtn = document.getElementById("cs-download");
    const compactBtn = document.getElementById("cs-compact");
    const actStatusEl = document.getElementById("cs-act-status");
    const CS_STORE_FILE_KINDS = ["chat", "tool", "code"];
    let labReady = false;      // is a Local LLM loaded on /lab? (gates ✦ Compact, as on the live page)

    function setActStatus(msg, cls) {
      if (!actStatusEl) return;
      actStatusEl.textContent = msg || "";
      actStatusEl.className = "cs-act-status" + (cls ? " " + cls : "");
    }

    function primaryChatId() {
      const meta = csCache && csCache.meta;
      return (meta && meta !== "pending" && meta.primary_chat_id) || "";
    }

    function syncViewActions() {
      const have = !!(csCache && csCache.meta !== "pending");
      const tx = activeTx();
      if (copyBtn) {
        copyBtn.disabled = !have;
        copyBtn.title = "copy this view's text to the clipboard";
      }
      if (dlBtn) {
        const kindOk = have && CS_STORE_FILE_KINDS.indexOf(tx) >= 0 && segEnabled(tx)
                       && !!(csCache.meta.kinds && csCache.meta.kinds[tx]);
        dlBtn.disabled = !kindOk;
        // A rolled pane owns several chat_ids and the VIEW aggregates all of them, but ⬇ streams
        // one file — so when there is more than one, say which is coming rather than implying the
        // download is everything on screen.
        const nFiles = (have && csCache.meta.kind_files && csCache.meta.kind_files[tx]) || 0;
        dlBtn.title = kindOk
          ? (nFiles > 1
             ? "download the newest of this session's " + nFiles + " " + tx + " store files"
             : "download this session's raw " + tx + " store file")
          : (tx === "all" ? "≡ All is a screen replay — it has no store file"
             : tx === "compacted" ? "the summary is a sidecar, not a store file — use ⎘ copy"
             : "no " + tx + " store for this session");
      }
      if (compactBtn) {
        const chatId = primaryChatId();
        compactBtn.disabled = !(chatId && labReady);
        // the LIVE page's tooltip, verbatim, for the not-ready state — one gate, one wording
        compactBtn.title = !chatId
          ? "no chat history to compact"
          : !labReady ? "start a Local LLM on the LAB page to enable compaction"
          : "compact via the Local LLM (saves a _compacted file)";
      }
    }

    if (copyBtn) {
      copyBtn.addEventListener("click", async () => {
        const text = body ? body.textContent || "" : "";
        if (!text) { setActStatus("nothing to copy", "err"); return; }
        try {
          await navigator.clipboard.writeText(text);
          setActStatus("copied " + text.length + " chars", "ok");
        } catch (e) {
          // clipboard API refused (permission / insecure context) — the old, always-available way
          try {
            const ta = document.createElement("textarea");
            ta.value = text;
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            document.body.appendChild(ta);
            ta.select();
            const ok = document.execCommand("copy");
            ta.remove();
            setActStatus(ok ? "copied " + text.length + " chars" : "copy refused", ok ? "ok" : "err");
          } catch (e2) { setActStatus("copy refused", "err"); }
        }
      });
    }

    if (dlBtn) {
      dlBtn.addEventListener("click", () => {
        if (dlBtn.disabled || !csCache) return;
        const tx = activeTx();
        // a plain navigation to the read-only streamer — the browser's own download, no blob built
        // from what this view happens to hold
        location.href = "/api/closed/session_store_file/" + encodeURIComponent(csCache.sid)
                        + "?kind=" + encodeURIComponent(tx);
        setActStatus("downloading the raw " + tx + " store…", "");
      });
    }

    if (compactBtn) {
      compactBtn.addEventListener("click", async () => {
        const chatId = primaryChatId();
        if (!chatId || compactBtn.disabled) return;
        const wantId = csCache.sid;
        compactBtn.disabled = true;
        setActStatus("compacting via the Local LLM…", "");
        try {
          // the SAME endpoint the live page's ✦ Compact posts to — with no pane_id, so it saves
          // the sidecar and injects nothing (injecting stays the live page's job)
          const r = await fetch("/api/chat_history/" + encodeURIComponent(chatId) + "/inject", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ mode: "compact" }),
          });
          const d = await r.json().catch(() => ({}));
          if (!(r.ok && d.ok)) throw new Error(d.error || ("compaction failed (" + r.status + ")"));
          setActStatus("summary saved (" + (d.chars || 0) + " chars)", "ok");
          if (csCache && csCache.sid === wantId) {
            csCache.meta.has_compacted = true;      // the ⎘ compacted sub-view exists now
            csCache.views.compacted = null;         // …and must be re-read, not served from cache
            setActive("compacted");
            renderView();
          }
        } catch (e) {
          setActStatus(String((e && e.message) || e || "compaction failed"), "err");
        } finally {
          syncViewActions();
        }
      });
    }

    async function refreshLabReady() {
      try {
        const r = await fetch("/api/lab/ping", { cache: "no-store" });
        const d = r.ok ? await r.json() : {};
        labReady = !!(d && d.ready);
      } catch (e) { /* keep the last known state */ }
      syncViewActions();
    }

    function metaLine(rec) {
      const bits = [rec.sid, rec.kind || "shell"];
      if (rec.started_at) bits.push("started " + fmtDayTime(rec.started_at));
      if (rec.closed_at) bits.push("closed " + fmtDayTime(rec.closed_at));
      if (rec.cwd) bits.push(rec.cwd);
      return bits.join(" · ");
    }

    // ✕ — delete this SESSION's chat history. A session can hold several chat_ids (a pane whose
    // identity rolled), so every one of them is deleted, and the store unlinks each chat's
    // tool_calls/code_history siblings with it. The RECORDING is never touched — that is the Pane
    // Recordings tab's concern. Partial failures are reported on the row, not swallowed.
    // The ONE per-session delete. Part 2's ✕ and part 3's 🧹 bulk cleanup both run exactly this —
    // the guards (live-pane refusal, sibling unlink, partial-failure reporting) live in the
    // endpoint, and there is a single call site so a bulk sweep can never take a shortcut past
    // them. Returns the list of failure strings (empty = every chat of this session is gone).
    async function deleteSessionChats(sid, ids) {
      const failed = [];
      for (const cid of ids || []) {
        try {
          const r = await fetch("/api/chat_history/" + encodeURIComponent(cid), { method: "DELETE" });
          const d = await r.json().catch(() => ({}));
          if (!(r.ok && d.ok)) {
            failed.push(cid.slice(-8) + ": " + (d.error || ("HTTP " + r.status)));
          } else if ((d.sibling_errors || []).length) {
            failed.push(cid.slice(-8) + ": " + d.sibling_errors.join("; "));
          }
        } catch (e) {
          failed.push(cid.slice(-8) + ": " + String((e && e.message) || e));
        }
      }
      rowErrors.delete(sid);
      refetchTopics([sid]);                  // re-read what survived
      // the right panel is showing what we just deleted — reselect so its meta (and the
      // 🔧/📝 gating) is re-read instead of leaving a stale view up
      if (csCache && csCache.sid === sid) select(sid);
      return failed;
    }

    function makeSessionDeleteBtn(rec, info) {
      if (!info) {
        return makeArmedDeleteBtn({ disabled: true, disabledTitle: "reading this session…" });
      }
      const ids = info.chat_ids || [];
      if (!ids.length || !info.has_store) {
        // no chat_ids at all, or every file already gone (the registry link outlives them).
        // `has_store` stays true while ANY sibling survives, so a partial failure is still retryable.
        return makeArmedDeleteBtn({ disabled: true, disabledTitle: "no chat history to delete" });
      }
      const many = ids.length > 1;
      return makeArmedDeleteBtn({
        title: (many ? "delete this session's " + ids.length + " chat histories"
                     : "delete this session's chat history")
               + " + their tool/code logs (the recording is kept)",
        onError: (msg) => setRowError(rec.sid, msg),
        onDelete: async () => {
          const failed = await deleteSessionChats(rec.sid, ids);
          renderList();
          if (failed.length) throw new Error("delete failed — " + failed.join(" · "));
        },
      });
    }

    // ✎ — name this session. The name is stored on its PRIMARY chat (the first of its chat_ids,
    // the same chat the automatic topic is read from), so a saved name always WINS over the topic
    // and clearing it falls back to the topic again.
    function makeSessionRenameBtn(rec, info) {
      const primary = (info && info.primary_chat_id) || "";
      if (!primary) {
        const btn = makeRenameBtnFor("no chat history to name", function () {});
        btn.disabled = true;
        return btn;
      }
      const title = ((info.chat_ids || []).length > 1
        ? "rename this session — saved on its primary chat " + primary
        : "rename this session (chat " + primary + ")");
      return makeRenameBtnFor(title, (btn) => {
        const row = btn.closest(".closed-row");
        if (!row || row.querySelector(".ch-name-edit")) return;   // already editing
        beginInlineRename({
          titleEl: row.querySelector(".cs-topic"),
          value: info.name,
          placeholder: "name this session… (empty clears)",
          refresh: () => { refetchTopics([rec.sid]); renderList(); },
          onError: (msg) => setRowError(rec.sid, msg),
          save: async (value) => {
            info.name = await saveChatName(primary, value);        // optimistic local update
          },
        });
      });
    }

    // ---- PART 3: 🧹 BULK CLEANUP — the sharpest tool on the page ---------------------------
    // Scope rules, in order, and none of them is a hardcoded "all shells":
    //   1. the target set STARTS as `filteredRows()` — the exact rows the list is showing, the
    //      same one definition the note counts. Nothing outside the current filter is reachable,
    //      so with an agent chip filter active a shell can't be swept and with the shells chip
    //      active an agent session can't be;
    //   2. then an AGE scope (default 7 days, editable) drops anything newer;
    //   3. then sessions with nothing left ON DISK drop out (`has_store`, not just a chat_id —
    //      the pane registry outlives a delete) — the armed count must be EXACT, never a promise
    //      of work that won't happen.
    // The delete itself is `deleteSessionChats` — part 2's ✕, unchanged, once per session, so
    // every guard applies. Recordings are never touched (this page has no recording write at all).
    const bulkBtn = document.getElementById("cs-bulk");
    const bulkPanel = document.getElementById("cs-bulk-panel");
    const bulkDaysEl = document.getElementById("cs-bulk-days");
    const bulkArmEl = document.getElementById("cs-bulk-arm");
    const bulkStatusEl = document.getElementById("cs-bulk-status");
    let bulkOpen = false;
    let bulkArmed = false;
    let bulkTimer = null;
    let bulkRunning = false;
    // The arm is bound to the SCOPE IT WAS SHOWN FOR. Without this an armed confirmation silently
    // retargets: arm on "delete 4 sessions?", change a chip / the search / the age box (or let the
    // 30 s poll move the archive), and the SECOND click would delete a set the operator never
    // confirmed — no fresh first click required (auditor finding 1). Any change to the fingerprint
    // disarms, so confirming always means confirming what the button said.
    let bulkArmPrint = "";

    // The exact set a click would act on, as a comparable string: the target sids in order plus
    // the age scope. Derived from bulkTargets() itself, so it can never drift from the work.
    function bulkFingerprint(targets) {
        return bulkDays() + "|" + (targets || bulkTargets()).map((rec) => rec.sid).join(",");
    }

    function bulkDays() {
      const v = parseInt((bulkDaysEl && bulkDaysEl.value) || "7", 10);
      return isFinite(v) && v >= 0 ? v : 7;
    }

    // Rules 1+2: the current filter result, narrowed by the age scope. Rule 3 (does it have
    // anything to delete?) needs each row's chat_ids, which arrive with the topics batch.
    function bulkScopeRows() {
      const cutoff = (Date.now() / 1000) - (bulkDays() * 86400);
      return filteredRows().filter((rec) => rowStamp(rec) <= cutoff);
    }

    // The EXACT rows a click would delete, right now. Every consumer (the armed count, the run)
    // calls this — the number on the button is never computed separately from the work.
    function bulkTargets() {
      return bulkScopeRows().filter((rec) => {
        const info = topicInfo.get(rec.sid);
        // `chat_ids` is a pane-REGISTRY link and the registry outlives a delete, so it alone would
        // count an already-emptied session — `has_store` is whether a FILE is still there.
        return !!(info && (info.chat_ids || []).length && info.has_store);
      });
    }

    // The scope rows whose chat_ids have NOT landed yet. The list only labels the rows it DREW
    // (a page of 50), so a filter with 270 shells in it would otherwise arm with a count of 50 —
    // an under-count on the sharpest control on the page. While any are outstanding the button
    // stays disabled and says so, and the missing batches are fetched.
    function bulkUnknownRows() {
      return bulkScopeRows().filter((rec) => !topicInfo.has(rec.sid));
    }

    function setBulkStatus(msg, cls) {
      if (!bulkStatusEl) return;
      bulkStatusEl.textContent = msg || "";
      bulkStatusEl.className = "cs-bulk-status" + (cls ? " " + cls : "");
    }

    function disarmBulk() {
      bulkArmed = false;
      bulkArmPrint = "";
      if (bulkTimer) { clearTimeout(bulkTimer); bulkTimer = null; }
      renderBulkArm();
    }

    function renderBulkArm() {
      if (!bulkArmEl) return;
      bulkArmEl.textContent = "";
      const unknown = bulkUnknownRows();
      if (unknown.length) {
        // fetch what the count is still missing, then re-render (ensureTopics is batched + cached)
        ensureTopics(unknown.map((rec) => rec.sid));
        const wait = el("button", "cs-bulk-go", "reading " + unknown.length + " more session"
                                                + (unknown.length === 1 ? "" : "s") + "…");
        wait.type = "button";
        wait.disabled = true;
        wait.title = "the exact count is still loading — the button arms once every session in "
                     + "the scope has been read";
        bulkArmEl.appendChild(wait);
        return;
      }
      const targets = bulkTargets();
      // The arm dies with the scope it was taken on — a changed chip / search / age box / poll
      // returns the button to its unarmed label instead of retargeting the confirmation.
      if (bulkArmed && bulkFingerprint(targets) !== bulkArmPrint) {
        bulkArmed = false;
        bulkArmPrint = "";
        if (bulkTimer) { clearTimeout(bulkTimer); bulkTimer = null; }
        setBulkStatus("the filter changed — arm again", "");
      }
      const n = targets.length;
      const label = bulkArmed
        ? "click again — delete " + n + " session" + (n === 1 ? "" : "s")
        : "delete " + n + " session" + (n === 1 ? "" : "s") + "?";
      const go = el("button", "cs-bulk-go" + (bulkArmed ? " armed" : ""), label);
      go.type = "button";
      go.disabled = !n || bulkRunning;
      go.title = n
        ? "the " + n + " session" + (n === 1 ? "" : "s") + " this filter shows, older than "
          + bulkDays() + " days — their chat/tool/code stores only, recordings are kept"
        : "nothing in the current filter is older than " + bulkDays() + " days with history to delete";
      go.addEventListener("click", () => {
        if (go.disabled) return;
        if (!bulkArmed) {
          bulkArmed = true;
          bulkArmPrint = bulkFingerprint(targets);   // this exact set, and nothing else
          bulkTimer = setTimeout(disarmBulk, DEL_ARM_MS);
          renderBulkArm();
          return;
        }
        const confirmed = bulkArmPrint;
        disarmBulk();
        runBulk(confirmed);
      });
      bulkArmEl.appendChild(go);
    }

    async function runBulk(confirmedPrint) {
      // Re-read the targets at RUN time, not the ones the label was drawn from: the 30 s poll or a
      // stray keystroke could have moved the filter since the arm. If they no longer ARE the set
      // that was confirmed, delete NOTHING — the operator agreed to a specific list, and the
      // render-time disarm above can be raced by a batch landing between the two clicks.
      const targets = bulkTargets();
      if (confirmedPrint && bulkFingerprint(targets) !== confirmedPrint) {
        setBulkStatus("the filter changed before the second click — nothing deleted, arm again",
                      "err");
        renderBulkArm();
        return;
      }
      if (!targets.length) { setBulkStatus("nothing to delete", "err"); return; }
      bulkRunning = true;
      renderBulkArm();
      let done = 0;
      const failures = [];
      for (const rec of targets) {
        setBulkStatus("deleting " + (done + 1) + " of " + targets.length + "…", "");
        const info = topicInfo.get(rec.sid);
        const failed = await deleteSessionChats(rec.sid, (info && info.chat_ids) || []);
        if (failed.length) failures.push(rec.sid.slice(-6) + ": " + failed.join("; "));
        else done += 1;
      }
      bulkRunning = false;
      // Report PARTIAL failure honestly — never "deleted N" when some sessions refused (a live
      // pane, a sibling that would not unlink).
      if (failures.length) {
        setBulkStatus("deleted " + done + " of " + targets.length + " — " + failures.length
                      + " failed: " + failures.join(" · "), "err");
      } else {
        setBulkStatus("deleted " + done + " session" + (done === 1 ? "" : "s"), "ok");
      }
      renderList();
      renderBulkArm();
    }

    function syncBulkControls() {
      if (!bulkBtn) return;
      // 🧹 only exists WITH a filter active — an unfiltered bulk delete over the whole archive is
      // not something this page offers.
      bulkBtn.hidden = !filterActive();
      if (bulkBtn.hidden && bulkOpen) { bulkOpen = false; disarmBulk(); }
      if (bulkPanel) bulkPanel.hidden = !bulkOpen;
      if (bulkOpen) renderBulkArm();
    }

    if (bulkBtn) {
      bulkBtn.addEventListener("click", () => {
        bulkOpen = !bulkOpen;
        bulkArmed = false;
        setBulkStatus("");
        syncBulkControls();
      });
    }
    if (bulkDaysEl) {
      bulkDaysEl.addEventListener("input", () => { disarmBulk(); setBulkStatus(""); });
    }

    // ---- PART 3: the row's store badges. A count that has LANDED renders even at zero (dimmed) —
    // "no tool calls" and "not loaded yet" must not look alike; a batch still in flight renders
    // nothing at all.
    function buildBadges(rec) {
      const box = el("span", "cs-badges");
      const c = countInfo.get(rec.sid);
      if (!c) return box;
      [["chat", "💬"], ["tool", "🔧"], ["code", "📝"]].forEach(([kind, glyph]) => {
        const n = c[kind] || 0;
        const b = el("span", "cs-badge" + (n ? "" : " zero"), glyph + " " + n);
        b.title = n + " " + kind + (n === 1 ? " entry" : " entries");
        box.appendChild(b);
      });
      return box;
    }

    // ---- PART 3: 📹 jump to this session's PANE RECORDING. The 📹 Pane Recordings tab is a list
    // whose every row is `<a href="/recordings/{sid}">` — so the sid's DEEP LINK into that tab
    // already exists, and this button is the same href reached from the session row instead of by
    // scrolling the tab. Nothing in the recordings tab's own logic is touched (the card's rule):
    // this only navigates to the URL that tab already points at.
    function makeRecordingJumpBtn(rec) {
      const btn = el("button", "ch-ren cs-jump", "📹");
      btn.title = "open this session's pane recording";
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();                     // jumping never selects the row
        location.href = "/recordings/" + encodeURIComponent(rec.sid);
      });
      return btn;
    }

    // `[finished photo] DD/MM HH:MM · [agent chip] · topic … 📹 ✎ ✕`, with the sid + cwd tail on a
    // dim second line (the sid is what a #<sid> deep-link names).
    function buildRow(rec) {
      const crashed = rec.state === "crashed";
      const row = el("div", "term-row closed-row" + (crashed ? " crashed" : "")
        + (rec.sid === selId ? " sel" : ""));
      row.dataset.id = rec.sid;
      row.appendChild(buildAvatar(rec));
      const b = el("div", "tr-body");
      const line = el("div", "cs-line");
      line.appendChild(el("span", "cs-when", fmtDayTime(rec.started_at)));
      const kind = String(rec.kind || "shell").toLowerCase();
      const chip = el("span", "cs-chip", kind);
      // an agent kind gets its brand colour (the SAME palette the + spawn buttons use); a shell
      // or unknown runtime keeps the neutral chip
      if (AGENT_KINDS.indexOf(kind) >= 0) chip.dataset.agent = kind;
      line.appendChild(chip);
      if (crashed) line.appendChild(el("span", "cs-crash-chip", "CRASHED"));

      const info = topicInfo.get(rec.sid) || null;
      const name = ((info && info.name) || "").trim();
      const topic = ((info && info.topic) || "").trim();
      // a saved NAME wins; else the automatic topic; until the batch lands (or for a session with
      // no history at all) the registry's own label/cwd tail stands in
      const shown = name || topic || rec.label || cwdTail(rec.cwd) || rec.sid;
      const title = el("div", "cs-topic" + (name ? " named" : ""), shown);
      title.title = name ? shown + " (operator name)" : shown;
      line.appendChild(title);

      line.appendChild(buildBadges(rec));

      const actions = el("span", "cs-actions");
      actions.appendChild(makeRecordingJumpBtn(rec));
      actions.appendChild(makeSessionRenameBtn(rec, info));
      actions.appendChild(makeSessionDeleteBtn(rec, info));
      line.appendChild(actions);
      b.appendChild(line);

      const sub = el("div", "cs-sub", rec.sid + (cwdTail(rec.cwd) ? " · " + cwdTail(rec.cwd) : ""));
      if (rec.cwd) sub.title = rec.cwd;
      b.appendChild(sub);
      if (crashed) {
        const context = rec.exit_context || {};
        const exit = context.exit_code === null || context.exit_code === undefined
          ? "exit unknown" : "exit " + context.exit_code;
        const reason = String(context.reason || "unexpected_process_exit").replace(/_/g, " ");
        const details = el("details", "cs-crash-tail");
        details.appendChild(el("summary", "", "crash tail · " + exit + " · " + reason));
        const pre = el("pre", "", "");
        const tail = Array.isArray(rec.crash_tail) ? rec.crash_tail.join("\n") : "";
        pre.textContent = tail || "(recorder tail empty — "
          + (rec.recorder_tail_pointer || "no tail pointer") + ")";
        details.appendChild(pre);
        b.appendChild(details);
      }
      const err = rowErrors.get(rec.sid);
      if (err) b.appendChild(el("div", "cs-err", err));
      row.appendChild(b);
      row.addEventListener("click", () => select(rec.sid));
      return row;
    }

    function renderList() {
      if (!listEl) return;
      // Don't clobber an in-progress row ACTION: an open rename editor, or an ARMED ✕ (a
      // rebuilt row would hand back a fresh, unarmed button and silently swallow the operator's
      // second click). Both states are short-lived — the edit's commit/cancel and the arm's
      // 3.5 s timeout each re-render when they end.
      if (listEl.querySelector(".ch-name-edit, .ch-del.armed")) return;
      listRendered = true;
      const keepScroll = listEl.scrollTop;
      listEl.textContent = "";
      if (!rows.length) {
        // the empty-note renders ONLY when the filtered count is truly zero — and it says WHY it
        // is zero, so an over-narrow filter never reads as an empty archive
        listEl.appendChild(el("div", "empty-note", filterActive()
          ? "no closed sessions match this filter"
          : "no closed sessions"));
        return;
      }
      const page = rows.slice(0, shown);
      let group = null;
      page.forEach((rec) => {
        const key = dayKey(rowStamp(rec));
        if (key !== group) {
          group = key;
          listEl.appendChild(el("div", "cs-group", groupLabel(rowStamp(rec))));
        }
        listEl.appendChild(buildRow(rec));
      });
      if (shown < rows.length) {
        listEl.appendChild(el("div", "empty-note", shown + " of " + rows.length + " — scroll for more"));
      }
      listEl.scrollTop = keepScroll;
      ensureTopics(page.map((rec) => rec.sid));   // label the rows we just drew (batched, cached)
      ensureCounts(page.map((rec) => rec.sid));   // …and badge them, over the SAME page of rows
    }

    if (listEl) {
      listEl.addEventListener("scroll", () => {
        if (shown >= rows.length) return;
        if (listEl.scrollTop + listEl.clientHeight >= listEl.scrollHeight - 240) {
          shown = Math.min(shown + PAGE, rows.length);
          renderList();
        }
      });
    }

    // ---- PART 3: KEYBOARD navigation. ↑/↓ move a CURSOR over the filtered rows, Enter opens the
    // cursor's session, Esc clears the search. Client-side only — nothing here fetches; ↑/↓ page
    // the list forward exactly like scrolling does when the cursor walks past the rendered page.
    // Deliberately NOT auto-selecting on ↑/↓: selection triggers the right panel's fetches, so
    // walking a long list would fire one per keypress. Enter is the commit.
    let cursor = -1;                 // index into `rows`; -1 = no cursor yet
    function syncCursor(scroll) {
      if (!listEl) return;
      listEl.querySelectorAll(".closed-row").forEach((r) => r.classList.remove("cursor"));
      const rec = rows[cursor];
      if (!rec) return;
      const row = listEl.querySelector('.closed-row[data-id="' + rec.sid + '"]');
      if (row) {
        row.classList.add("cursor");
        if (scroll) row.scrollIntoView({ block: "nearest" });
      }
    }
    function moveCursor(delta) {
      if (!rows.length) return;
      if (cursor < 0) cursor = rows.findIndex((rec) => rec.sid === selId);
      cursor = Math.max(0, Math.min(rows.length - 1, (cursor < 0 ? 0 : cursor + delta)));
      if (cursor >= shown) {          // walked past the rendered page — page forward, as scroll does
        shown = Math.min(rows.length, (Math.floor(cursor / PAGE) + 1) * PAGE);
        renderList();
      }
      syncCursor(true);
    }
    if (listEl) {
      listEl.addEventListener("keydown", (ev) => {
        if (ev.key === "ArrowDown") { ev.preventDefault(); moveCursor(1); }
        else if (ev.key === "ArrowUp") { ev.preventDefault(); moveCursor(-1); }
        else if (ev.key === "Enter") {
          const rec = rows[cursor];
          if (rec) { ev.preventDefault(); select(rec.sid); }
        } else if (ev.key === "Escape") { ev.preventDefault(); clearSearch(); }
      });
    }
    // Esc clears the search from the SEARCH BOX too — that is where a hand naturally is after typing.
    function clearSearch() {
      if (!searchEl || !searchEl.value) return;
      searchEl.value = "";
      searchText = "";
      cursor = -1;
      applyFilter(true);
      searchEl.focus();
    }
    if (searchEl) {
      searchEl.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape") { ev.preventDefault(); clearSearch(); }
        else if (ev.key === "ArrowDown") { ev.preventDefault(); if (listEl) listEl.focus(); moveCursor(1); }
      });
    }

    function select(id) {
      selId = id;
      document.querySelectorAll(".closed-row").forEach((r) => r.classList.toggle("sel", r.dataset.id === id));
      // read from the UNFILTERED archive: a selection can outlive the filter that found it
      const rec = allRows.find((x) => x.sid === id);
      if (titleEl) titleEl.textContent = rec ? (rec.label || id) : id;
      if (metaEl) metaEl.textContent = rec ? metaLine(rec) : id;
      csCache = { sid: id, meta: "pending", views: {}, chatFromStore: false };  // per-selection cache
      const wantId = id;
      fetch("/api/closed/session_history/" + encodeURIComponent(id))
        .then((r) => r.json())
        .then((d) => {
          if (!csCache || csCache.sid !== wantId) return;   // selection moved on
          csCache.meta = (d && d.ok) ? d : { kinds: {}, has_history: false };
          renderView();
        })
        .catch(() => {
          if (!csCache || csCache.sid !== wantId) return;
          csCache.meta = { kinds: {}, has_history: false };
          renderView();
        });
      renderView();   // paints the loading state now; the meta call re-renders on landing
    }

    segs.forEach((b) => b.addEventListener("click", () => {
      if (b.disabled) return;
      setActive(b.getAttribute("data-tx"));
      renderView();
    }));

    // ---- #<sid> deep-links: a fragment that names a closed session selects it on load
    // (paging the list until its row exists) and on later hashchange. A fragment that is
    // NOT a recordings sid (e.g. a train run id riding ?tab=train-history#<run-id>) is
    // ignored here — train_history.js owns those; the ?tab= behavior is unchanged.
    function hashSid() {
      const h = (location.hash || "").replace(/^#/, "");
      // matched against the UNFILTERED archive: a deep-link must still resolve when the current
      // filter (e.g. the default "shells hidden") would not have drawn that row — admitSid then
      // widens the filter so it is visible rather than silently selecting an invisible row.
      return (h && allRows.some((rec) => rec.sid === h)) ? h : null;
    }

    // A deep-link OUT-RANKS the filter: widen the filter just enough to admit this sid, exactly as
    // the operator would by clicking its chip (never by clearing their whole filter). It cannot
    // reach a SHELL row — those are not in `allRows` (part 4) — so a #<sid> naming one is simply
    // not a closed-session link here, exactly as a train run id is not.
    function admitSid(sid) {
      const rec = allRows.find((x) => x.sid === sid);
      if (!rec || rows.some((x) => x.sid === sid)) return false;
      if (searchText) { searchText = ""; if (searchEl) searchEl.value = ""; }
      if (chipsActive()) filterKinds.add(rowBucket(rec));   // no chips = every bucket already in
      saveFilterPref();
      syncChips();
      applyFilter(true);
      return true;
    }

    function selectHashTarget() {
      const sid = hashSid();
      if (!sid) return false;
      admitSid(sid);
      const idx = rows.findIndex((rec) => rec.sid === sid);
      if (idx >= shown) {   // page the list forward until the row is in the DOM
        shown = Math.min(rows.length, (Math.floor(idx / PAGE) + 1) * PAGE);
        renderList();
      }
      select(sid);
      const row = listEl && listEl.querySelector('.closed-row[data-id="' + sid + '"]');
      if (row) row.scrollIntoView({ block: "nearest" });
      return true;
    }

    window.addEventListener("hashchange", () => {
      if (allRows.length) selectHashTarget();   // no-op unless the fragment is a closed sid
    });

    async function refresh() {
      try {
        const r = await fetch("/api/recordings", { cache: "no-store" });
        const recs = ((await r.json()).recordings || [])
          // PART 4: closed AND not a shell. This ONE seam is where the page decides what a
          // closed SESSION is, so every consumer below inherits it — the list, the note's
          // counts, the chips, the keyboard cursor, the #<sid> deep-link and 🧹 bulk cleanup
          // (which can therefore never even see a shell, let alone sweep one). /api/recordings
          // itself is unchanged — the 📹 Pane Recordings tab reads the same feed and still
          // lists every recording there is.
          .filter((rec) => rec && rec.sid && rec.open === false && !isShellRow(rec))
          // newest first by the stamp the rows DISPLAY (started_at), so the list reads
          // monotonic top-to-bottom; first_seen is the fallback for a startless row.
          .sort((a, b) => (b.started_at || b.first_seen || 0)
                        - (a.started_at || a.first_seen || 0));
        // Re-render ONLY when the id sequence actually moved — a 4,686-row archive must
        // not rebuild its DOM on every poll (scroll position + selection survive). The
        // first fetch always renders (listRendered is false), even when empty. Compared on
        // the UNFILTERED set: what moved is the archive, not the filter's view of it.
        const moved = !listRendered || recs.length !== allRows.length
          || recs.some((rec, i) => !allRows[i] || allRows[i].sid !== rec.sid);
        allRows = recs;
        if (moved) applyFilter(false);   // re-derives `rows`, re-renders, restates the note
      } catch (e) { /* keep last good list */ }
      // Header stats keep their original source: the workflow-unit archive the header
      // reports on (units / needs-fix / workflows) — separate from the closed-pane list.
      try {
        const wr = await fetch("/api/workflows", { cache: "no-store" });
        const units = (await wr.json()).units || [];
        const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
        set("h-total", units.length);
        set("h-workflows", units.filter((u) => u.kind === "workflow").length);
        set("h-needsfix", units.filter((u) => u.status_col === "needs_fix").length);
      } catch (e) { /* keep last good stats */ }
      if (!selId && rows.length) {
        // a #<sid> deep-link wins the initial selection; else the newest closed session
        if (!selectHashTarget()) select(rows[0].sid);
      }
    }
    loadFinishedPhotos();   // one fetch: each agent kind's LOCKED·FINISHED row thumbnail
    // ✦ Compact's gate — a Local LLM loaded on /lab (re-checked on the poll); the first check is
    // the poll's own first call, never a second request beside it.
    awaitedEvery(refreshLabReady, 30000, true);
    awaitedEvery(refresh, 30000, true);
    makeWsClient({ onReconnect: refresh, onSnapshot: function () {}, onUpsert: refresh, onRemove: refresh });
  }

  applyStoredTheme();   // apply saved colors on every page load (before paint settles)

  // -------------------------------------------------------------- update beacon
  // A long-lived tab (/live, the galleries) can silently run a STALE frontend after a
  // redeploy — the 2026-07-12 lesson: a pre-deploy tab kept last week's voice.js and none of
  // the new Settings picks applied. The body carries the build token it was rendered with
  // (data-asset-v); poll the server's current token and OFFER a reload on mismatch — a
  // banner with a button, never a forced reload (that would throw away the operator's in-page work).
  // Returns {check} so the update pill (update_pill.js) can trigger an immediate check
  // right after its own update finishes, instead of waiting for the 60s poll below.
  var _updateBeacon = (function updateBeacon() {
    var loaded = document.body ? (document.body.getAttribute("data-asset-v") || "") : "";
    if (!loaded) return { check: function () {} };  // page doesn't participate (no token stamped)
    var shown = false;
    function showBanner() {
      if (shown) return;
      shown = true;
      var bar = document.createElement("div");
      bar.className = "obs-update-banner";
      bar.appendChild(document.createTextNode("Observatory updated — this tab runs an older version. "));
      var btn = document.createElement("button");
      btn.className = "obs-update-reload";
      btn.textContent = "Reload now";
      btn.addEventListener("click", function () { window.location.reload(); });
      bar.appendChild(btn);
      var x = document.createElement("button");
      x.className = "obs-update-dismiss";
      x.textContent = "✕";
      x.title = "keep the old version for now";
      x.addEventListener("click", function () { bar.remove(); });
      bar.appendChild(x);
      document.body.appendChild(bar);
    }
    function check() {
      return fetch("/api/asset_v").then(function (r) { return r.json(); }).then(function (d) {
        if (d && d.ok && d.v && String(d.v) !== loaded) showBanner();
      }).catch(function () {});                // server briefly down (restart) -> just try later
    }
    awaitedEvery(check, 60000);
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) check();           // returning to the tab is the moment staleness bites
    });
    return { check: check };
  })();

  // -------------------------------------------------------------- export
  window.Observatory = {
    startLive: startLive,
    startGallery: startGallery, startGcgGallery: startGcgGallery, startClosed: startClosed,
    checkAssetVersion: _updateBeacon.check,
  };
})();

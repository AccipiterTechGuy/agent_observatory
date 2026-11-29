// TRAIN-MODULE: 🌿 Worktrees — the top bar's chip + panel. Lists every train worktree still on disk
// (GET /api/train/worktrees, biggest first) and deletes one on ✕ (POST /api/train/worktrees/delete).
// The server owns every rule (conveyor_engine/worktrees.py): only a registered .train-worktrees/<run>
// checkout, never one a run still uses, uncommitted work only with force, and the branch is kept.
// Here: a clean worktree is a two-click ✕ ("delete?"); one with changes opens a confirm that lists
// the files it would lose. All text goes in via textContent.
(function () {
  "use strict";
  var btn = document.getElementById("tc-wt-btn");
  var panel = document.getElementById("tc-wt-panel");
  var countEl = document.getElementById("tc-wt-count");
  var sizeEl = document.getElementById("tc-wt-size");
  if (!btn || !panel) return;

  var SHOWN = 10;
  var state = { rows: [], total: 0, filter: "all", showAll: false, msg: "", msgErr: false,
                confirmFor: "", busy: false, loaded: false };
  var armTimer = null;

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function fmtBytes(b) {
    if (b == null) return "?";
    if (b >= 1e9) return (b / 1e9).toFixed(1) + " GB";
    if (b >= 1e6) return Math.round(b / 1e6) + " MB";
    return Math.max(1, Math.round(b / 1e3)) + " kB";
  }
  function key(r) { return r.repo + "|" + r.run_id; }

  function load() {
    return fetch("/api/train/worktrees", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d || !d.ok) throw new Error((d && d.error) || "list failed");
        state.rows = d.worktrees || [];
        state.total = d.total_bytes || 0;
        state.loaded = true;
        paintChip();
        if (!panel.hidden) render();
      })
      .catch(function (e) {
        countEl.textContent = "?";
        sizeEl.textContent = "";
        state.msg = "Could not list worktrees: " + e.message; state.msgErr = true;
        if (!panel.hidden) render();
      });
  }
  function paintChip() {
    countEl.textContent = String(state.rows.length);
    sizeEl.textContent = state.rows.length ? "· " + fmtBytes(state.total) : "";
  }

  function visibleRows() {
    var f = state.filter;
    return state.rows.filter(function (r) {
      if (f === "clean") return !r.changed;
      if (f === "changed") return r.changed > 0;
      if (f === "shipped" || f === "blocked") return r.status === f;
      return true;
    });
  }
  function bulkTargets() {
    return state.rows.filter(function (r) { return r.status === "shipped" && !r.changed && !r.in_use; });
  }

  function post(row, force) {
    return fetch("/api/train/worktrees/delete", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ repo: row.repo, run_id: row.run_id, force: !!force }),
    }).then(function (r) { return r.json().then(function (d) { return { status: r.status, d: d || {} }; }); });
  }

  function del(row, force) {
    if (state.busy) return;
    state.busy = true; state.msg = "Deleting " + row.run_id + "…"; state.msgErr = false; render();
    post(row, force).then(function (res) {
      state.busy = false;
      if (res.d.ok) {
        state.confirmFor = "";
        state.msg = "Deleted " + row.run_id + " — freed " + fmtBytes(res.d.freed_bytes) +
          " (branch " + (res.d.branch_kept || "kept") + " kept)";
        return load();
      }
      if (res.d.code === "dirty") {       // changed since the list was read: show the confirm
        row.changed = (res.d.changes || []).length || row.changed;
        row.changes = res.d.changes || row.changes;
        state.confirmFor = key(row); state.msg = ""; render(); return;
      }
      state.msg = "Not deleted: " + (res.d.error || ("HTTP " + res.status)); state.msgErr = true;
      return load();
    }).catch(function () {
      state.busy = false; state.msg = "Delete request failed"; state.msgErr = true; render();
    });
  }

  function bulkDelete() {
    var targets = bulkTargets();
    if (!targets.length || state.busy) return;
    var bytes = targets.reduce(function (n, r) { return n + (r.size_bytes || 0); }, 0);
    if (!window.confirm("Delete " + targets.length + " clean shipped worktree(s) (" + fmtBytes(bytes) +
                        ")? Their branches are kept.")) return;
    state.busy = true; render();
    var done = 0, failed = 0;
    targets.reduce(function (p, row) {
      return p.then(function () {
        return post(row, false).then(function (res) { if (res.d.ok) done++; else failed++; })
          .catch(function () { failed++; });
      });
    }, Promise.resolve()).then(function () {
      state.busy = false;
      state.msg = "Deleted " + done + " worktree(s)" + (failed ? ", " + failed + " refused" : "");
      state.msgErr = failed > 0;
      return load();
    });
  }

  function rowEl(r) {
    var row = el("div", "tc-wt-row");
    row.appendChild(el("div", "tc-wt-run", r.run_id));
    var card = el("div", "tc-wt-card");
    card.appendChild(el("div", null, r.card_title || r.card_slug || "(no run record)"));
    card.appendChild(el("div", "repo", r.repo_display || r.repo));
    card.title = r.path;
    row.appendChild(card);
    row.appendChild(el("span", "tc-wt-st " + (r.status || "").replace(/[^a-z_]/g, ""), r.status || "?"));
    row.appendChild(el("div", "tc-wt-ch" + (r.changed ? " dirty" : ""),
                       r.changed ? r.changed + " changed" : "clean"));
    row.appendChild(el("div", "tc-wt-sz", fmtBytes(r.size_bytes)));
    if (r.in_use) {
      var landing = /landing/.test(r.busy_reason || "");
      var lock = el("div", "tc-wt-lock", landing ? "landing" : "in use");
      lock.title = r.busy_reason || "a train run is still using this worktree";
      row.appendChild(lock);
    } else {
      var x = el("button", "tc-wt-del", "✕");
      x.type = "button";
      x.setAttribute("aria-label", "Delete worktree " + r.run_id);
      x.disabled = state.busy;
      x.addEventListener("click", function () {
        if (r.changed) { state.confirmFor = state.confirmFor === key(r) ? "" : key(r); render(); return; }
        if (x.classList.contains("armed")) { clearTimeout(armTimer); del(r, false); return; }
        x.classList.add("armed"); x.textContent = "delete?";
        clearTimeout(armTimer);
        armTimer = setTimeout(function () { x.classList.remove("armed"); x.textContent = "✕"; }, 3000);
      });
      row.appendChild(x);
    }
    if (state.confirmFor === key(r)) {
      var c = el("div", "tc-wt-confirm");
      c.appendChild(el("b", null, "Delete " + r.run_id + " and its " + r.changed + " uncommitted change(s)?"));
      c.appendChild(el("pre", null, (r.changes || []).join("\n") +
                       (r.changed > (r.changes || []).length ? "\n… " + (r.changed - r.changes.length) + " more" : "")));
      c.appendChild(el("div", null, "The branch train/" + r.run_id + " is kept; only the folder and these changes go."));
      var acts = el("div", "acts");
      var keep = el("button", null, "Keep it"); keep.type = "button";
      keep.addEventListener("click", function () { state.confirmFor = ""; render(); });
      var go = el("button", "go", "Delete with changes"); go.type = "button"; go.disabled = state.busy;
      go.addEventListener("click", function () { del(r, true); });
      acts.appendChild(keep); acts.appendChild(go); c.appendChild(acts);
      row.appendChild(c);
    }
    return row;
  }

  function render() {
    panel.textContent = "";
    var head = el("div", "tc-wt-head");
    var t = el("div");
    t.appendChild(el("div", "tc-wt-title", "Train worktrees kept after their runs"));
    var changed = state.rows.filter(function (r) { return r.changed; }).length;
    t.appendChild(el("div", "tc-wt-sum", state.loaded
      ? state.rows.length + " kept · " + fmtBytes(state.total) + " on disk · " + changed +
        " with uncommitted changes · branches are never deleted"
      : "Loading…"));
    head.appendChild(t);
    var close = el("button", "tc-wt-x", "✕"); close.type = "button"; close.setAttribute("aria-label", "Close");
    close.addEventListener("click", hide);
    head.appendChild(close);
    panel.appendChild(head);

    var filters = el("div", "tc-wt-filters");
    [["all", "All " + state.rows.length], ["clean", "Clean " + (state.rows.length - changed)],
     ["changed", "Uncommitted " + changed], ["shipped", "Shipped"], ["blocked", "Blocked"]].forEach(function (f) {
      var b = el("button", null, f[1]); b.type = "button";
      b.setAttribute("aria-pressed", String(state.filter === f[0]));
      b.addEventListener("click", function () { state.filter = f[0]; state.showAll = false; render(); });
      filters.appendChild(b);
    });
    panel.appendChild(filters);

    var rows = visibleRows();
    if (state.loaded && !rows.length) panel.appendChild(el("div", "tc-wt-empty", "No worktrees here."));
    (state.showAll ? rows : rows.slice(0, SHOWN)).forEach(function (r) { panel.appendChild(rowEl(r)); });

    var foot = el("div", "tc-wt-foot");
    var msg = el("div", "msg" + (state.msgErr ? " err" : ""), state.msg);
    msg.setAttribute("role", "status");
    foot.appendChild(msg);
    if (rows.length > SHOWN && !state.showAll) {
      var more = el("button", "tc-wt-more", "Show " + (rows.length - SHOWN) + " more"); more.type = "button";
      more.addEventListener("click", function () { state.showAll = true; render(); });
      foot.appendChild(more);
    }
    var targets = bulkTargets();
    if (targets.length) {
      var bytes = targets.reduce(function (n, r) { return n + (r.size_bytes || 0); }, 0);
      var bulk = el("button", null, "Delete all clean shipped (" + targets.length + " · " + fmtBytes(bytes) + ")");
      bulk.type = "button"; bulk.disabled = state.busy;
      bulk.addEventListener("click", bulkDelete);
      foot.appendChild(bulk);
    }
    panel.appendChild(foot);
  }

  function show() {
    panel.hidden = false; btn.setAttribute("aria-expanded", "true");
    state.msg = ""; state.msgErr = false; render(); load();
  }
  function hide() {
    panel.hidden = true; btn.setAttribute("aria-expanded", "false"); state.confirmFor = "";
  }
  btn.addEventListener("click", function () { if (panel.hidden) show(); else hide(); });
  document.addEventListener("click", function (e) {
    if (panel.hidden) return;
    // judge inside/outside by the dispatch path: a click that re-renders the panel detaches its target
    var path = e.composedPath ? e.composedPath() : [];
    if (path.indexOf(panel) >= 0 || path.indexOf(btn) >= 0 || panel.contains(e.target) || btn.contains(e.target)) return;
    hide();
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !panel.hidden) { hide(); btn.focus(); } });

  load();
})();

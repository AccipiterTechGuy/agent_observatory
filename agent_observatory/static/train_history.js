// TRAIN-MODULE: 🗄 CREW TRAIN HISTORY (T3a) — read-only run browser for /train_history.
// Fetches /api/train/history (list) and /api/train/history/<run_id> (detail, lazy on
// first expand). All text is inserted via textContent/DOM nodes — never innerHTML with
// interpolated strings — so log/run.json content can never execute as markup.
(function () {
  "use strict";

  var wrap = document.getElementById("th-wrap");
  var hint = document.getElementById("th-hint");

  var ENTRY_RE = /^\[([^\]]+)\]\s*([^()]*?)\s*\(([^)]*)\)\s*:\s*(.*)$/;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }

  function badgeClass(state) {
    if (state === "shipped") return "th-badge th-badge-shipped";
    if (state === "blocked") return "th-badge th-badge-blocked";
    return "th-badge th-badge-unknown";
  }

  function badgeText(state) {
    if (state === "shipped") return "✅ shipped";
    if (state === "blocked") return "⛔ blocked";
    return "unknown";
  }

  function verdictTailText(vt) {
    if (!vt) return "—";
    return vt.kind + " (" + vt.role + ") — " + vt.text;
  }

  function renderLog(container, text) {
    container.textContent = "";
    if (!text) {
      container.appendChild(el("div", "th-loading", "(empty log)"));
      return;
    }
    var lines = text.split("\n");
    lines.forEach(function (line) {
      if (!line) return;
      if (line.charAt(0) === "[") {
        var m = ENTRY_RE.exec(line);
        var row = el("div", "th-entry");
        if (m) {
          row.appendChild(el("span", null, "[" + m[1] + "] "));
          row.appendChild(el("span", null, m[2] + " "));
          row.appendChild(el("span", "th-entry-role", "(" + m[3] + "): "));
          row.appendChild(el("span", null, m[4]));
        } else {
          row.textContent = line;
        }
        container.appendChild(row);
      } else {
        container.appendChild(el("div", "th-entry th-entry-comment", line));
      }
    });
  }

  function renderRecordings(container, sids) {
    container.textContent = "";
    if (!sids || !sids.length) {
      container.appendChild(el("div", "th-loading", "no pane recordings linked to this run yet."));
      return;
    }
    sids.forEach(function (sid) {
      var a = document.createElement("a");
      a.href = "/recordings/" + encodeURIComponent(sid);
      a.textContent = "📹 " + sid;
      container.appendChild(a);
    });
  }

  function loadDetail(row, runId) {
    var logBox = row.querySelector(".th-log");
    var jsonBox = row.querySelector(".th-json");
    var recBox = row.querySelector(".th-recordings");
    logBox.textContent = "loading…";
    fetch("/api/train/history/" + encodeURIComponent(runId))
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (d) {
        renderLog(logBox, d.log_text || "");
        jsonBox.textContent = JSON.stringify(d.run_json || {}, null, 2);
        renderRecordings(recBox, (d.meta || {}).pane_session_ids);
        row.dataset.loaded = "1";
      })
      .catch(function (e) {
        logBox.textContent = "";
        logBox.appendChild(el("div", "th-error", "failed to load: " + e.message));
      });
  }

  function toggleRow(row, runId) {
    var opening = !row.classList.contains("open");
    row.classList.toggle("open");
    if (opening && !row.dataset.loaded) loadDetail(row, runId);
  }

  function rowEl(run) {
    var row = el("div", "th-row");
    row.id = run.run_id;

    var head = el("div", "th-row-head");
    head.appendChild(el("span", "th-caret", "▶"));
    head.appendChild(el("span", "th-runid", run.run_id));
    var titleWrap = el("span", null);
    titleWrap.appendChild(el("span", "th-title", run.title || run.card_slug || "(untitled)"));
    if (run.title && run.card_slug) {
      titleWrap.appendChild(document.createTextNode(" "));
      titleWrap.appendChild(el("span", "th-slug", "(" + run.card_slug + ")"));
    }
    head.appendChild(titleWrap);
    head.appendChild(el("span", badgeClass(run.terminal_state), badgeText(run.terminal_state)));
    head.appendChild(el("span", "th-verdict-tail", verdictTailText(run.verdict_tail)));
    head.appendChild(el("span", "th-spacer"));
    head.appendChild(el("span", "th-times",
      "departed " + (run.created_at || "—") + " · updated " + (run.updated_at || "—")));
    head.addEventListener("click", function () { toggleRow(row, run.run_id); });
    row.appendChild(head);

    var detail = el("div", "th-detail");
    detail.appendChild(el("h4", null, "log.md"));
    detail.appendChild(el("div", "th-log"));
    detail.appendChild(el("h4", null, "run.json"));
    detail.appendChild(el("div", "th-json"));
    detail.appendChild(el("h4", null, "pane recordings"));
    detail.appendChild(el("div", "th-recordings"));
    row.appendChild(detail);

    return row;
  }

  function openFromHash() {
    var hash = (location.hash || "").replace(/^#/, "");
    if (!hash) return;
    var row = document.getElementById(hash);
    if (!row || !row.classList.contains("th-row")) return;
    row.classList.add("open");
    if (!row.dataset.loaded) loadDetail(row, hash);
    row.scrollIntoView({ block: "start" });
  }

  function render(runs) {
    wrap.textContent = "";
    if (!runs.length) {
      wrap.appendChild(el("div", "th-hint", "no train runs yet — the first departure lands here."));
      return;
    }
    runs.forEach(function (run) { wrap.appendChild(rowEl(run)); });
    openFromHash();
  }

  fetch("/api/train/history")
    .then(function (r) { return r.json(); })
    .then(function (d) { render(d.runs || []); })
    .catch(function (e) {
      wrap.textContent = "";
      wrap.appendChild(el("div", "th-error", "failed to load run history: " + e.message));
    });

  window.addEventListener("hashchange", openFromHash);
})();

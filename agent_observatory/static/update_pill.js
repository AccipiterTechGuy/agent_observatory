/* update_pill.js — the header "Update available" pill (train card: observatory self-update).
 *
 * Loaded on EVERY page (alongside app.js or obs_header.js — whichever a page already
 * uses), each of which stamps a `<span class="update-pill" id="update-indicator" ...>`
 * in its header. This file is the ONE place that widget is wired, so the behavior is
 * identical everywhere instead of drifting across ten templates.
 *
 * GET /api/update/status is cheap (server throttles its own git-fetch to hourly) and
 * NEVER blocks anything here — an unknown status shows the pill as "Update status unknown",
 * and its panel says WHY (unknownReason); an up-to-date status hides it, and a failed poll
 * leaves it as it was. The panel
 * (commit subjects + "Update now") is built entirely in JS, not template markup, so
 * adding this widget did not require a modal in every page.
 *
 * "Update now" is BUTTON-ONLY (§2 of the card) — nothing in this file polls /api/update/run
 * or fetches it on its own; only a real click does. After the server reports the update
 * finished, the EXISTING asset-v beacon (app.js's updateBeacon) is nudged to check
 * immediately so the user sees the "reload" banner without waiting for its 60s poll —
 * still never a forced reload.
 */
(function () {
  "use strict";

  var POLL_IDLE_MS = 5 * 60 * 1000;   // pill freshness while nothing is running
  var POLL_RUN_MS = 2000;             // live step progress while an update is in flight

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function fmtStep(step) {
    var names = { gate: "checking for active runs", fetch: "fetching origin", preflight: "preflight",
                  ff: "fast-forwarding", deps: "re-syncing dependencies", assets: "refreshing assets",
                  restart: "restarting services" };
    return names[step.step] || step.step;
  }

  function init() {
    var pill = document.getElementById("update-indicator");
    if (!pill || pill.dataset.wired === "1") return;
    pill.dataset.wired = "1";
    var dot = pill.querySelector(".update-dot");
    var label = pill.querySelector(".update-label");

    var panel = el("div", "update-panel");
    panel.hidden = true;
    document.body.appendChild(panel);

    var lastStatus = null;
    var running = false;
    var pollTimer = null;

    function schedule(ms) {
      if (pollTimer) clearTimeout(pollTimer);
      pollTimer = setTimeout(poll, ms);
    }

    function renderPill(status) {
      if (!status) {
        pill.style.display = "none";
        return;
      }
      if (status.unknown) {
        // "network-down = unknown, shown honestly" (card §2) — surfaced, not hidden,
        // so the user can still open the panel and see WHY (Remote status unknown).
        pill.style.display = "";
        pill.classList.remove("dirty");
        pill.classList.add("unknown");
        if (label) label.textContent = "Update status unknown";
        return;
      }
      pill.classList.remove("unknown");
      if (status.commits_behind <= 0) {
        pill.style.display = "none";
        return;
      }
      pill.style.display = "";
      pill.classList.toggle("dirty", !!status.dirty || !!status.diverged);
      if (label) label.textContent = "Update available (" + status.commits_behind + ")";
    }

    // Why the remote status is unknown, in the server's own words — it used to read "network
    // unreachable" for every case (no upstream branch, not a git checkout, a git error…).
    function unknownReason(status) {
      if (!status) return "Could not read the update status from the observatory.";
      if (status.error) return "Remote status unknown: " + status.error;
      if (status.fetch_ok === false) {
        // git's raw stderr: never show a credential embedded in a remote URL (user:token@host)
        var why = String(status.fetch_error || "").replace(/\/\/[^\/@\s]+@/g, "//");
        return "Could not fetch from origin" + (why ? ": " + why : " (network unreachable?)") + ".";
      }
      if (!status.remote_commit) {
        var ref = status.detached || !status.branch ? "origin/HEAD" : "origin/" + status.branch;
        return "No upstream to compare with — " + ref + " was not found.";
      }
      return "Remote status unknown.";
    }

    function renderPanel(status) {
      panel.textContent = "";
      var h = el("div", "update-panel-h", "Observatory update");
      panel.appendChild(h);

      if (!status || status.unknown) {
        panel.appendChild(el("div", "update-panel-msg", unknownReason(status)));
      } else if (status.commits_behind <= 0) {
        panel.appendChild(el("div", "update-panel-msg", "Up to date at " + (status.current_commit || "").slice(0, 8) + "."));
      } else {
        panel.appendChild(el("div", "update-panel-msg",
          status.commits_behind + " commit(s) behind origin/" + (status.branch || "?") + ":"));
        var list = el("ul", "update-commit-list");
        (status.commit_subjects || []).slice(0, 20).forEach(function (line) {
          list.appendChild(el("li", null, line));
        });
        panel.appendChild(list);
        if (status.dirty || status.diverged) {
          panel.appendChild(el("div", "update-panel-warn",
            status.dirty ? "Working tree is dirty — update will refuse until it is clean."
                          : "Local history has diverged from origin — update will refuse."));
        }
      }

      var progress = status && status.progress;
      if (progress && (progress.running || progress.steps.length)) {
        var steps = el("ul", "update-progress-list");
        (progress.steps || []).forEach(function (s) {
          var li = el("li", s.ok ? "ok" : "bad", fmtStep(s) + " — " + s.message);
          steps.appendChild(li);
        });
        panel.appendChild(steps);
        if (!progress.running && progress.ok === false) {
          panel.appendChild(el("div", "update-panel-warn",
            progress.refused ? ("Refused: " + progress.reason)
              : progress.reason ? ("Update failed: " + progress.reason)   // e.g. the helper never started
              : "Update failed — see steps above."));
        }
        if (!progress.running && progress.ok) {
          panel.appendChild(el("div", "update-panel-msg", "Update complete — server is back."));
        }
      }

      var btn = el("button", "btn update-now", running ? "Updating…" : "Update now");
      btn.disabled = running || !status || status.unknown || status.commits_behind <= 0 ||
                     status.dirty || status.diverged;
      btn.addEventListener("click", startUpdate);
      panel.appendChild(btn);
    }

    function positionPanel() {
      // Anchor to the PILL's own position, not the page edge — unlike the settings
      // gear (always the header's rightmost control), this pill can sit anywhere
      // among the header buttons. Clamp so it never runs off the right edge either.
      var r = pill.getBoundingClientRect();
      var width = panel.offsetWidth || 340;
      var left = r.left + window.scrollX;
      var maxLeft = window.scrollX + document.documentElement.clientWidth - width - 8;
      if (left > maxLeft) left = Math.max(8, maxLeft);
      panel.style.right = "auto";
      panel.style.left = left + "px";
      panel.style.top = (r.bottom + window.scrollY + 6) + "px";
    }

    function togglePanel() {
      panel.hidden = !panel.hidden;
      if (!panel.hidden) {
        positionPanel();
        renderPanel(lastStatus);   // don't wait for the next poll to show content
      }
    }

    function poll() {
      fetch("/api/update/status", { cache: "no-store" }).then(function (r) { return r.json(); })
        .then(function (d) {
          lastStatus = d;
          renderPill(d);
          if (!panel.hidden) renderPanel(d);
          running = !!(d.progress && d.progress.running);
          if (running && window.Observatory && window.Observatory.checkAssetVersion) {
            // no-op mid-run; the version only actually changes once the restart lands
          } else if (d.progress && !d.progress.running && d.progress.ok &&
                     window.Observatory && window.Observatory.checkAssetVersion) {
            window.Observatory.checkAssetVersion();
          }
          schedule(running ? POLL_RUN_MS : POLL_IDLE_MS);
        })
        // While an update runs, the server RESTARTS itself — a failed poll is expected then, and
        // dropping to the 5-minute idle cadence left the panel on "Updating…" long after the
        // server was back. Keep the run cadence until a poll answers.
        .catch(function () { schedule(running ? POLL_RUN_MS : POLL_IDLE_MS); });
    }

    function startUpdate() {
      if (!window.confirm("Pull the latest commits, re-sync dependencies, and restart the observatory now?")) return;
      running = true;
      renderPanel(lastStatus);
      fetch("/api/update/run", { method: "POST", cache: "no-store" }).then(function (r) {
        return r.json().then(function (d) { return { status: r.status, body: d }; });
      }).then(function (res) {
        if (!res.body || !res.body.ok) {
          running = false;
          renderPanel(lastStatus);
          window.alert((res.body && res.body.error) || "update could not be started");
          return;
        }
        schedule(POLL_RUN_MS);
      }).catch(function () {
        running = false;
        renderPanel(lastStatus);
        window.alert("update request failed");
      });
    }

    pill.addEventListener("click", togglePanel);
    document.addEventListener("click", function (e) {
      // Judge "inside" by the click's dispatch PATH, not e.target: "Update now" re-renders the
      // panel (renderPanel), which DETACHES the clicked button before this document handler
      // runs — panel.contains(target) was then false, so confirming an update closed the panel
      // and hid its "Updating…" progress.
      var path = e.composedPath ? e.composedPath() : [];
      var inside = path.indexOf(panel) >= 0 || path.indexOf(pill) >= 0
        || panel.contains(e.target) || pill.contains(e.target);
      if (!panel.hidden && !inside) {
        panel.hidden = true;
      }
    });
    window.addEventListener("resize", function () { if (!panel.hidden) positionPanel(); });

    poll();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();

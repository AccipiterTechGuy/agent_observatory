/* train/card.js — a card in a column (✏️ ⚙ ⛔ ✅; the rail yard draws 🚉 🚂 itself): its title,
 * chips and ◀ ▶ nudge, and the body its column calls for — the 📄 spec tile, the fitting yard,
 * the ⛔ box (cause · who raised it · the SU's ruling) and ⏹ Stop & clear.
 */

import {
  board, COLUMNS, el, elapsedSince, fmtDate, post, RUN_ID_RE, STATUS_LABEL, toast
} from "./core.js";
import { compSummary, launchBlock, loadoutEditor, loadoutReadonly, shortRow } from "./loadout.js";
import { cardBySlug, refresh, render, shipSel, wireCardDrag } from "./board.js";
import { cardLane, laneCount } from "./lanes.js";
import { blockCause, durBetween, endedRun, frozenBehind, raisedText, rulingText } from "./run.js";
import { clockOf } from "./tabs.js";
import { repoLine, specTile } from "./spec.js";
import { showPop } from "./drawer.js";

export function statusSlot(card) {
  var frag = document.createDocumentFragment();
  if (card.status === "in_progress") {
    var slot = el("div", "tc-slot");
    slot.appendChild(el("span", "tc-slot-lbl", "crew"));
    var cid = el("div", "tc-crewid");
    if (card.crew_id) cid.appendChild(el("span", null, card.crew_id));
    else cid.appendChild(el("span", "ph", "crew id — assigned on departure (T3)"));
    slot.appendChild(cid);
    var run = el("div", "tc-runrow");
    run.appendChild(el("span", "tc-elapsed", "⏱ " + elapsedSince(card.updated_at)));
    var hold = el("button", "tc-inertbtn", "⏸ HOLD"); hold.type = "button"; hold.disabled = true;
    hold.title = "inert in T1 — hold/resume wiring lands in T4";
    var logb = el("button", "tc-inertbtn", "👁 log"); logb.type = "button"; logb.disabled = true;
    logb.title = "inert in T1 — live log wiring lands in T3";
    run.appendChild(hold); run.appendChild(logb);
    slot.appendChild(run);
    if (card.verdict) {
      var tail = el("div", "tc-verdict-tail", card.verdict);
      tail.title = "last verdict";
      slot.appendChild(tail);
    }
    frag.appendChild(slot);
  }
  return frag;
}

// ⛔ the verdict note — free text, mirrored from the run (shown in the drawer, editable).
export function verdictNote(card) {
  var ta = el("textarea", "tc-verdict");
  ta.placeholder = "Why it is blocked — the crew's verdict lands here; edit to add a note.";
  ta.value = card.verdict || "";
  ta.setAttribute("aria-label", "verdict note");
  ta.addEventListener("blur", function () {
    if (ta.value === (card.verdict || "")) return;
    post("/api/train/card/" + card.slug + "/update", { verdict: ta.value })
      .then(function (d) { card.verdict = d.card.verdict; })
      .catch(function (e) { toast("Save failed: " + e.message); });
  });
  return ta;
}
// ⏹ STOP & CLEAR — a ⛔ card's run is usually over, but a BLOCKER shows ⛔ while its run waits on
// the supervisor's ruling. Either way this ends it: a live engine is halted, a dead run is ended,
// its lane's lock is released and its panes are closed. null when the card has no train run.
export function stopClearBtn(card) {
  if (!card.crew_id || !RUN_ID_RE.test(card.crew_id)) return null;
  var clr = el("button", "tc-stopclear", "⏹ Stop & clear run");
  clr.type = "button";
  clr.title = "Halt this card's run if it is still alive (e.g. a BLOCKER waiting on the supervisor), "
    + "release its lane's lock and close its panes";
  clr.addEventListener("click", function (e) {
    e.stopPropagation();
    if (!window.confirm("Stop & clear run " + card.crew_id + "? If its engine is still running "
      + "(a BLOCKER waiting on the supervisor's ruling) it is halted and AUTO-FEED is disarmed; "
      + "if the run already ended, its block reason is kept. Either way its lane's lock is "
      + "released and its panes are closed. The card stays ⛔ (movable).")) return;
    post("/api/train/stop", { card: card.slug })
      .then(function (d) { if (d && d.note) toast("⏹ " + d.note, 8000); refresh(); })
      .catch(function (err) { toast("Stop failed: " + err.message); refresh(); });
  });
  return clr;
}

// The columns a HUMAN may move a card between, in board order — 🚂 IN PROGRESS omitted
// because only the engine moves cards into or out of it (train_store.move_card's by=
// "engine" rule). So ◀ ▶ from 🚉 ON RAILS reaches ⛔ BLOCKED directly, hopping the rail.
var NUDGE_COLS = COLUMNS.map(function (c) { return c.key; })
                        .filter(function (k) { return k !== "in_progress"; });

function nudgeTarget(status, dir) {
  var i = NUDGE_COLS.indexOf(status);
  if (i < 0) return null;                       // in_progress — engine-owned, no arrows
  return NUDGE_COLS[i + dir] || null;           // null at either end of the board
}

function arrowsEl(card) {
  var wrap = el("div", "tc-arrows");
  if (card.status === "in_progress") {
    // Not merely disabled — say WHY, since this is the one column a human genuinely cannot
    // move a card out of. ⏹ STOP is the documented way out.
    var lockNote = el("span", "tc-arrow-locked", "🚂");
    lockNote.title = "🚂 In Progress is engine-owned — press ⏹ STOP to halt the run first";
    wrap.appendChild(lockNote);
    return wrap;
  }
  [["◀", -1], ["▶", 1]].forEach(function (pair) {
    var glyph = pair[0], dir = pair[1];
    var target = nudgeTarget(card.status, dir);
    var b = el("button", "tc-arrow", glyph);
    b.type = "button";
    if (!target) {
      b.disabled = true;
      b.title = dir < 0 ? "already in the first column" : "already in the last column";
    } else {
      var label = STATUS_LABEL[target] || target;
      b.title = "move to " + label + " (added last)";
      b.setAttribute("aria-label", "move " + card.title + " to " + label);
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();                   // never let the click reach a card handler
        b.disabled = true;                      // no double-fire while the POST is in flight
        // No `order` → the store appends to the end of the destination column.
        post("/api/train/card/" + card.slug + "/move", { status: target })
          .then(refresh)
          .catch(function (e) {
            b.disabled = false;
            toast(e.message);                   // e.g. the seal gate's "loadout not sealed…"
          });
      });
    }
    wrap.appendChild(b);
  });
  return wrap;
}

export function cardEl(card, waiting) {
  var c = el("div", "tc-card");
  c.dataset.slug = card.slug;
  c.setAttribute("draggable", "true");
  if (waiting) c.classList.add("tc-waiting");
  if (card.status === "loadout" && card.sealed) c.classList.add("tc-is-sealed");
  // 🎫 a tracked card takes its track colour as the card OUTLINE — same lane, same
  // colour everywhere on the board (LOADOUT + ON RAILS+). Untracked keeps the default.
  if (card.track) c.classList.add("tc-track-" + card.track);

  if (waiting) {
    c.appendChild(el("div", "tc-waitnote", "🚦 waiting for the rail to clear"));
  }

  var top = el("div", "tc-card-top");
  if (card.status === "designing") {
    var inp = el("input", "tc-title");
    inp.type = "text"; inp.value = card.title;
    inp.setAttribute("aria-label", "card title");
    inp.addEventListener("keydown", function (e) { if (e.key === "Enter") inp.blur(); });
    inp.addEventListener("blur", function () {
      var v = inp.value.trim();
      if (!v || v === card.title) { inp.value = card.title; return; }
      post("/api/train/card/" + card.slug + "/update", { title: v })
        .then(function (d) { card.title = d.card.title; })
        .catch(function (e) { toast("Save failed: " + e.message); inp.value = card.title; });
    });
    top.appendChild(inp);
  } else {
    top.appendChild(el("div", "tc-title", card.title));
  }
  // ◀ ▶ COLUMN NUDGE — drag-and-drop without the drag. A long board makes a drag span
  // most of the screen (and a mis-drop lands the card in the wrong column), so each card
  // also carries two arrows that move it one column at a time, appended LAST in the
  // destination (same as an order-less drop).
  //
  // 🚂 IN PROGRESS is SKIPPED, not stepped into: that column is engine-owned and the store
  // refuses a human move either way (press ⏹ STOP instead), so an arrow that targeted it
  // could only ever 400. A card that IS in progress gets no arrows at all.
  //
  // Everything else stays server-enforced — the seal gate still refuses an unsealed card
  // entering 🚉 ON RAILS, and its 400 text is what the toast shows.
  top.appendChild(arrowsEl(card));

  // ✅ SHIPPED cards carry a checkbox for the column's bulk delete (see shipBar).
  if (card.status === "shipped") {
    var pick = el("input", "tc-pick");
    pick.type = "checkbox"; pick.checked = !!shipSel[card.slug];
    pick.title = "select for bulk delete";
    pick.setAttribute("aria-label", "select " + card.title);
    if (pick.checked) c.classList.add("tc-picked");
    pick.addEventListener("change", function () {
      if (pick.checked) shipSel[card.slug] = true; else delete shipSel[card.slug];
      render();
    });
    top.insertBefore(pick, top.firstChild);
  }

  var del = el("button", "tc-del", "×");
  del.type = "button"; del.title = "delete card";
  del.addEventListener("click", function () {
    if (!window.confirm("Delete card “" + card.title + "”?")) return;
    post("/api/train/card/" + card.slug + "/delete", {})
      .then(refresh).catch(function (e) { toast("Delete failed: " + e.message); });
  });
  top.appendChild(del);
  c.appendChild(top);

  var chips = el("div", "tc-chips");
  // ✅ / ⛔ say it once: the column header already names the status, so no status chip there
  var ended = card.status === "shipped" || card.status === "blocked";
  if (!ended) chips.appendChild(el("span", "tc-chip st-" + card.status, STATUS_LABEL[card.status] || card.status));
  // 🎫 T<n> lane chip, in the track colour (shown as soon as a track is picked + on rails+)
  if (card.track) chips.appendChild(el("span", "tc-chip tc-tchip tc-tchip-" + card.track, "🎫 T" + card.track));
  // ⛔ shows its loadout rows, so the crew is not repeated as a chip
  if (card.status !== "blocked") chips.appendChild(el("span", "tc-comp", compSummary(card.roles)));
  if (card.created_at) chips.appendChild(el("span", "tc-date", fmtDate(card.created_at)));
  c.appendChild(chips);

  // DESIGNING = the spec paste box + an OPTIONAL 📁 repo path (observed 2026-07-05:
  // "repo path can be defined either at design or loadout — if empty on design,
  // must add at loadout"). The repo is part of the idea; the LOADOUT seal gate
  // still enforces it before the rails. No other knobs here.
  if (card.status === "designing") {
    // 📄 the spec tile + 📁 where it builds; both open the card drawer (specTile)
    c.appendChild(specTile(card));
    c.appendChild(repoLine(card));
  }

  // ✅ SHIPPED = as small as a Designing card: 📄 Spec + 📁. The merge, the run, the handoffs,
  // the crew and the log are in the drawer (a click anywhere on the card opens it).
  if (card.status === "shipped") {
    c.appendChild(specTile(card));
    c.appendChild(repoLine(card));
  }
  // ⛔ BLOCKED = what stopped it (cause · who raised it · the SU's ruling · when · the 🎫 chain it
  // freezes), ⚖ the operator's ruling / resume door, 📄 Spec, the loadout as it departed, and
  // ⏹ Stop & clear. The rest is in the drawer.
  if (card.status === "blocked") {
    c.appendChild(blockBox(card));
    c.appendChild(rulePanel(card));
    c.appendChild(specTile(card));
    c.appendChild(loadoutReadonly(card));
    c.appendChild(launchBlock(card));
    var clr = stopClearBtn(card);
    if (clr) c.appendChild(clr);
  }
  if (ended) {
    c.classList.add("tc-opens");
    c.addEventListener("click", function (e) {
      if (e.target.closest("button, input, textarea, select, a, .tc-launch")) return;
      showPop(card, cardLane(card, laneCount()), null, c, true, false);
    });
  }

  // ⚙ LOADOUT = the fitting yard: editable per-role selectors + live sequence + seal.
  if (card.status === "loadout") {
    var snl = shortRow(card);
    if (snl) c.appendChild(snl);
    c.appendChild(loadoutEditor(card));
  } else if (card.status !== "designing" && !ended) {
    // ON RAILS and beyond: read-only loadout summary + collapsible sequence.
    c.appendChild(statusSlot(card));
    c.appendChild(loadoutReadonly(card));
    c.appendChild(launchBlock(card));
  }

  wireCardDrag(c);
  return c;
}
export function repaintBlockBox(slug) {
  var old = board.querySelector('.tc-why[data-slug="' + slug + '"]'), card = cardBySlug(slug);
  if (old && card && card.status === "blocked") old.replaceWith(blockBox(card));
  // the ⚖ panel is re-drawn only when what it offers changes — never under a half-typed ruling
  var oldR = board.querySelector('.tc-rule[data-slug="' + slug + '"]');
  if (oldR && card && card.status === "blocked" && oldR.dataset.mode !== ruleMode(card)) oldR.replaceWith(rulePanel(card));
}
// ⚖ what the operator can do from a ⛔ card, read from its run.json: "held" (the run is alive and
// waits for an OPERATOR RULING), "blocked" (the run ENDED — rule, then resume it), or "none".
function ruleMode(card) {
  var R = endedRun(card), st = R && R.run ? String(R.run.status || "") : "";
  return st === "held" || st === "blocked" ? st : "none";
}
// ⚖ THE OPERATOR'S DOOR on a ⛔ card — the page's `trainctl rule` / `trainctl resume`.
//   HELD   → your ruling + "⚖ Rule & continue": one OPERATOR RULING entry; the live driver picks it
//            up on its next poll and hands it verbatim to the role the HOLD named (default CO).
//   ENDED  → an optional ruling + "▶ Resume run": the ruling first (if any), then the run resumes on
//            its own worktree / branch / panes from the newest verdict or ruling in its log.
// Empty (mode "none") until the run is read, or when there is nothing to rule on.
function rulePanel(card) {
  var mode = ruleMode(card), box = el("div", "tc-rule");
  box.dataset.slug = card.slug; box.dataset.mode = mode;
  if (mode === "none") { box.hidden = true; return box; }
  var R = endedRun(card), hold = (R.run && R.run.hold) || {}, to = hold.to || "CO";
  var held = mode === "held";
  // a pop-up refusal is the ENGINE failing to drive a pane — never a role's HOLD (2026-11-18)
  var engineErr = held && hold.source === "popup";
  // a message the train typed whose text stayed in the pane's input box (2026-11-28)
  var notDelivered = held && hold.source === "not_delivered";
  // a seat's CLI out of quota: a WAIT the run ends by itself at the reset (card send-gate-finish-
  // the-train-s-own-send); a hold whose own send the train finishes by itself (one Enter, looked
  // at every few seconds) — both may still be ruled on at any time
  var quotaWait = held && hold.source === "quota";
  // a quota whose limit rule STOPS for a person (Kimi's 7-day window …): no automatic reset
  var quotaHuman = quotaWait && hold.quota && hold.quota.auto === false;
  var finishing = held && !quotaWait && hold.finish && !hold.finish.spent;
  var head = el("div", "tc-rule-head", quotaHuman ? "⛽ Out of quota — no reset the train can wait for; rule when it is back → " + to
                                     : quotaWait ? "⏳ Waiting for quota — the run goes on by itself at the reset (or rule now) → " + to
                                     : finishing ? "⏳ The train finishes its own send by itself (it looks every " + (hold.finish.every_s || 20) + " s) — or rule → " + to
                                     : engineErr ? "⚠ Engine error — drive it by hand, then rule → " + to
                                     : notDelivered ? "⚠ Not delivered — check the pane (the hold says what it showed and what to do), then rule → " + to
                                     : held ? "⚖ Held for your ruling → " + to
                                             : "⚖ Run ended — rule (optional), then resume");
  if (held && hold.question) head.title = hold.question;
  box.appendChild(head);
  var ta = el("textarea", "tc-rule-text");
  ta.rows = 2;
  ta.placeholder = held ? "Your ruling — it goes verbatim to the " + to + " (e.g. \"A\", or your own words)"
                        : "Optional ruling the run resumes from (leave empty to resume as it stands)";
  ta.setAttribute("aria-label", "operator ruling for " + card.title);
  // the question's lettered options — "(A, recommended)", "(B)", "- C:" — as one-click picks
  if (held && hold.question) {
    var seen = {}, picks = el("div", "tc-rule-picks");
    String(hold.question).replace(/(?:\(|^|\s|-\s)([A-E])(?:[,):]|\s—)/g, function (_m, k) {
      if (seen[k]) return; seen[k] = true;
      var b = el("button", "tc-rule-pick", k); b.type = "button";
      b.title = "fill in “" + k + "” as the ruling";
      b.addEventListener("click", function (e) { e.stopPropagation(); ta.value = k; ta.focus(); });
      picks.appendChild(b);
    });
    if (Object.keys(seen).length > 1) box.appendChild(picks);
  }
  box.appendChild(ta);
  var go = el("button", "tc-rule-go", held ? "⚖ Rule & continue" : "▶ Resume run");
  go.type = "button";
  go.title = held ? "Append ONE ‘OPERATOR RULING’ to run " + card.crew_id + " (trainctl rule) — the run "
                    + "resumes on the engine's next poll, at the " + to
                  : "Continue run " + card.crew_id + " on its own worktree and branch (trainctl resume) — "
                    + "your ruling, if any, is filed first";
  go.addEventListener("click", function (e) {
    e.stopPropagation();
    var text = ta.value.trim();
    if (held && !text) { toast("Write your ruling first — it goes verbatim to the " + to + "."); ta.focus(); return; }
    if (!held && !window.confirm("Resume run " + card.crew_id + "? It drives real panes on its own worktree"
      + (text ? ", starting from your ruling." : ", from the newest verdict in its log."))) return;
    go.disabled = true;
    var rule = text ? post("/api/train/rule/" + card.slug, { text: text }) : Promise.resolve(null);
    rule.then(function (d) {
      if (held) { toast("⚖ " + ((d && d.next) || "ruling filed"), 8000); return; }
      return post("/api/train/resume/" + card.slug, {}).then(function (r) {
        toast("▶ resumed run " + r.run_id + " on lane " + r.lane + " at the " + r.role + " — " + (r.from || ""), 8000);
      });
    }).then(function () { ta.value = ""; refresh(); })
      .catch(function (err) { go.disabled = false; toast((held ? "Ruling" : "Resume") + " failed: " + err.message, 8000); });
  });
  box.appendChild(go);
  return box;
}
// ⛔ the box at the top of a blocked card. The column says "blocked"; this says why.
function blockBox(card) {
  var box = el("div", "tc-why");
  box.dataset.slug = card.slug;
  var R = endedRun(card), c = blockCause(card, R);
  box.appendChild(el("b", null, c.kind === "stop" ? "⏹ Stopped by operator" : c.why));
  var line = function (text, cls) { if (text) box.appendChild(el("span", "s" + (cls ? " " + cls : ""), text)); };
  if (c.kind !== "stop") line(raisedText(c));
  // the ruling's reasoning is in the drawer; the card says only how SU ruled, and when
  line(c.ruling ? "SU ruled " + c.ruling.kind + " · " + c.ruling.e.t : rulingText(c), c.pending ? "warn" : null);
  if (R || c.e) line([c.at ? fmtDate(c.at) + " · " + clockOf(c.at) : "", c.from && c.at ? "ran " + durBetween(c.from, c.at) : "",
                      c.rework + " rework" + (c.rework === 1 ? "" : "s")].filter(Boolean).join(" · "));
  var wait = frozenBehind(card);
  if (wait.length) line("🎫 T" + card.track + " frozen — " + wait.length + " card" + (wait.length === 1 ? " waits" : "s wait") + " behind it", "bad");
  return box;
}

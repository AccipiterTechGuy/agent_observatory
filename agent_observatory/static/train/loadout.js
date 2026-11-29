/* train/loadout.js — the crew a card departs with: the launch sequence resolved from the real
 * agent_config, the ⚙ LOADOUT fitting yard (agent · model · reasoning per role, 🎫 track,
 * 📁 repo, short name, the ✓ seal), and the read-only loadout + collapsible launch sequence the
 * later columns show. Agent names are drawn in their own CLI colour.
 */

import { ABBR, AUTO, el, post, STATE, toast, trackMax } from "./core.js";
import { refresh } from "./board.js";

// launch-sequence blocks the user has expanded — preserved across re-renders.
var expanded = Object.create(null);

// ---- launch sequence (resolved from the real agent_config) ----------------
// e.g. SU · claude → /model opus → /effort high → brief(role+job+where)
// A step whose value is `auto` (or missing) is OMITTED — the CLI keeps its own
// default (honest preview of exactly what will be typed, and what won't).
function agentCfg(agent) {
  var agents = (STATE.agent_config || {}).agents || {};
  return agents[agent] || {};
}
function agentOpts(agent, key) {
  var v = agentCfg(agent)[key];
  var list = Array.isArray(v) ? v : [];
  // FAVOURITES narrow the MODEL picker only, and only when the operator set some: none starred =
  // the whole probed catalog, exactly as before. Star a few (Settings § Crew Train) and the
  // picker shows those instead — opencode alone probes 100+ ids, of which a handful run without
  // a provider key. Never a validation rule: the server still accepts any real model, so a card
  // already carrying an unstarred one keeps working.
  if (key !== "models") return list;
  var favs = agentCfg(agent).favorites;
  if (!Array.isArray(favs) || !favs.length) return list;
  var keep = list.filter(function (m) { return favs.indexOf(m) >= 0; });
  return keep.length ? keep : list;
}
// The REASONING options for a role, narrowed to the picked MODEL's efforts when the
// agent carries an `efforts_by_model` map (codex: per-model reasoning tiers, live-probed
// and recalibrated as models change upstream). Model `auto` (or a slug with no map entry)
// ⇒ the flat `efforts` union, exactly as before.
function agentEfforts(agent, model) {
  var ebm = agentCfg(agent).efforts_by_model;
  if (ebm && model && model !== AUTO() && Array.isArray(ebm[model])) return ebm[model];
  return agentOpts(agent, "efforts");
}
// Codex sets model AND effort through ONE combined picker (no `/effort` command, inline
// `/model <slug>` doesn't switch) — so its preview can't be a per-line omit-if-auto list.
// Mirror conveyor_engine/panes.codex_picker_plan: nothing when both auto; else one honest
// `/model <slug|(current)> · <effort>` step (a `(current)` model = default model, chosen effort).
function codexPreviewSteps(lo) {
  var model = lo.model && lo.model !== AUTO() ? lo.model : null;
  var effort = lo.effort && lo.effort !== AUTO() ? lo.effort : null;
  if (!model && !effort) return [];
  var s = "/model " + (model || "(current)");
  if (effort) s += " · " + effort;
  return [s];
}
function resolveSeq(role, lo) {
  if (lo.agent === "codex") return { role: role, agent: lo.agent, steps: codexPreviewSteps(lo) };
  var tmpl = agentCfg(lo.agent).setup_template || [];
  var vals = { model: lo.model, effort: lo.effort };
  var steps = [];
  tmpl.forEach(function (t) {
    var m = /\{(\w+)\}/.exec(String(t));
    if (m) {
      var v = vals[m[1]];
      if (v === undefined || v === null || v === "" || v === AUTO()) return;  // omit
      steps.push(String(t).replace(/\{\w+\}/, v));
    } else {
      steps.push(String(t));
    }
  });
  return { role: role, agent: lo.agent, steps: steps };
}
function seqRow(role, lo, card) {
  var r = resolveSeq(role, lo);
  var row = el("div", "tc-seq");
  row.appendChild(el("span", "role", r.role + " · " + r.agent));
  var after = role === "CO2" ? switchAfterText(card) : "";
  if (after) {
    row.appendChild(el("span", "arrow", " → "));
    row.appendChild(el("span", null, after));
  }
  r.steps.forEach(function (s) {
    row.appendChild(el("span", "arrow", " → "));
    row.appendChild(el("span", "cmd", s));
  });
  row.appendChild(el("span", "arrow", " → "));
  row.appendChild(el("span", null, "brief"));
  return row;
}

// ---- the OPTIONAL second coder (CO2) ----------------------------------------
// A loadout MAY name a second coder the auditor can switch the run to. It is never a 4th fixed
// role: absent / null means unset, and every view below shows it ONLY when it is set (the editor
// always offers its row, with a "— none —" agent that saves `CO2: null`).
export function optionalKeys() { return STATE.optional_role_keys || []; }
// The seats a card's loadout actually fills: the three roles, then any optional seat that is set.
export function seatKeys(card) {
  var lo = (card && card.loadout) || {};
  return STATE.role_keys.concat(optionalKeys().filter(function (k) { return !!lo[k]; }));
}
// ⚠ the seal-time warning the store gives too (train_store.loadout_warnings): CO2 on the SAME
// agent:model as the auditor means the auditor would check its own model's work. Never a refusal.
export function loadoutWarnings(card) {
  var lo = (card && card.loadout) || {}, co2 = lo.CO2, au = lo.AU;
  if (!co2 || !au || co2.agent !== au.agent || co2.model !== au.model) return [];
  return ["CO2 and AU are the same agent:model (" + co2.agent + ":" + co2.model
    + ") — the auditor would check its own model's work"];
}

// How many times back before the backup coder takes over: the card's own number, else Settings'.
// Null from a server that sends no number: every view below then leaves it out.
function switchAfter(card) {
  return card.coder_switch_after != null ? card.coder_switch_after : STATE.coder_switch_after;
}
function switchAfterText(card) {
  var n = switchAfter(card);
  return n == null ? "" : "after " + n + (n === 1 ? " time back" : " times back");
}
// The editor's line under the CO2 row. A number still coming from Settings reads dim, like `auto`.
function switchAfterRow(card) {
  var row = el("label", "tc-lo-switch");
  var own = card.coder_switch_after != null;
  row.title = (own ? "This card's own number. " : "From Settings. Pick a number to give this card its own. ")
    + "The auditor can still switch sooner.";
  row.appendChild(el("span", null, "Switch after"));
  var sel = el("select");
  sel.setAttribute("aria-label", "CO2 switch after");
  for (var n = STATE.switch_after_min; n <= STATE.switch_after_max; n++) {
    var o = el("option", null, String(n)); o.value = String(n);
    if (n === switchAfter(card)) o.selected = true;
    sel.appendChild(o);
  }
  if (!own) sel.classList.add("is-auto");
  sel.addEventListener("change", function () {
    post("/api/train/card/" + card.slug + "/update", { coder_switch_after: parseInt(sel.value, 10) })
      .then(refresh).catch(function (e) { toast("Save failed: " + e.message); });
  });
  row.appendChild(sel);
  row.appendChild(el("span", null, "times back"));
  return row;
}

export function compSummary(roles) {
  return STATE.role_keys.map(function (k) {
    return k + " " + (ABBR[(roles || {})[k]] || "?");
  }).join(" · ");
}

// ---- ⚙ LOADOUT editor (only in the LOADOUT column) ------------------------
// Persist a single role's change, then refresh. The server re-validates + CLAMPS
// any model/effort the newly-chosen agent doesn't offer down to `auto`, and any
// loadout edit UNSEALS the card (what you saw is what departs).
// A `null` patch CLEARS an optional seat (CO2 "— none —"); a set optional seat is resent with
// every save, or the server would read its absence as "cleared".
function saveLoadout(card, role, patch) {
  var lo = {};
  seatKeys(card).forEach(function (k) {
    lo[k] = Object.assign({}, card.loadout[k]);
  });
  lo[role] = patch === null ? null : Object.assign({}, lo[role], patch);
  post("/api/train/card/" + card.slug + "/update", { loadout: lo })
    .then(function (d) {
      (d && d.warnings || []).forEach(function (w) { toast("⚠ " + w, 6000); });
      return refresh();
    }).catch(function (e) { toast("Save failed: " + e.message); });
}

function loSelect(card, role, field, options) {
  var seat = card.loadout[role] || null;      // an unset optional seat (CO2) is null
  var cur = seat ? seat[field] : "";
  var optional = optionalKeys().indexOf(role) >= 0;
  var sel = el("select");
  sel.setAttribute("aria-label", role + " " + field);
  // An optional seat's AGENT starts with "— none —" (unset; saves `CO2: null`); its model and
  // reasoning have nothing to pick until an agent is chosen.
  if (optional && field === "agent") {
    var oNone = el("option", null, "— none —"); oNone.value = "";
    if (!seat) oNone.selected = true;
    sel.appendChild(oNone);
  }
  if (optional && !seat && field !== "agent") {
    var oDash = el("option", null, "—"); oDash.value = "";
    sel.appendChild(oDash);
    sel.disabled = true;
    return sel;
  }
  // `auto` is first on MODEL/REASONING only — omit-the-line / use-the-CLI-default
  // (stale guard). NEVER on AGENT: a role always briefs a concrete agent
  // (store rejects agent:"auto" too — this keeps the UI honest).
  if (field !== "agent") {
    var oAuto = el("option", null, AUTO()); oAuto.value = AUTO();
    if (cur === AUTO()) oAuto.selected = true;
    sel.appendChild(oAuto);
  }
  options.forEach(function (m) {
    var o = el("option", null, m); o.value = m;
    if (cur === m) o.selected = true;
    sel.appendChild(o);
  });
  if (cur === AUTO()) sel.classList.add("is-auto");
  if (optional && !seat) sel.classList.add("is-auto");
  sel.addEventListener("change", function () {
    var patch = {};
    if (optional && field === "agent" && !sel.value) {
      saveLoadout(card, role, null);           // "— none —" — the second coder is cleared
      return;
    }
    if (field === "agent") {
      // switching agent gives a clean slate — its model/effort lists differ.
      patch = { agent: sel.value, model: AUTO(), effort: AUTO() };
    } else {
      patch[field] = sel.value;
    }
    saveLoadout(card, role, patch);
  });
  return sel;
}

// 🎫 TRACK picker (LOADOUT only) — a row of CSS colour DOTS: ∅ none + Track 1..N, the
// selected one ringed. Rendered as dots (not a native <select>) so all 8 lane colours —
// including teal + magenta-pink, which have no circle emoji — show honestly. Changing
// the lane is a fitting change, so the store unseals (pull back to change).
function setTrack(card, v) {
  post("/api/train/card/" + card.slug + "/update", { track: v })
    .then(refresh).catch(function (e) { toast("Save failed: " + e.message); });
}
function trackRow(card) {
  var wrap = el("div", "tc-lo-track");
  wrap.appendChild(el("span", "tc-lo-track-lbl", "🎫 Track"));
  var dots = el("div", "tc-track-dots");
  var none = el("button", "tc-tdot tc-tdot-none" + (card.track == null ? " sel" : ""));
  none.type = "button"; none.title = "— none — (independent)";
  none.setAttribute("aria-label", "no track");
  none.addEventListener("click", function () { setTrack(card, null); });
  dots.appendChild(none);
  for (var n = 1; n <= trackMax(); n++) {
    (function (n) {
      var d = el("button", "tc-tdot tc-tdot-" + n + (card.track === n ? " sel" : ""));
      d.type = "button"; d.title = "Track " + n; d.setAttribute("aria-label", "Track " + n);
      d.addEventListener("click", function () { setTrack(card, n); });
      dots.appendChild(d);
    })(n);
  }
  wrap.appendChild(dots);
  return wrap;
}

// 📁 REPO PATH input (LOADOUT only) — tilde-canonical (~/…); the server normalises any
// form to ~/… on save (and the seal gate refuses an empty/nonexistent path). A change
// unseals (WHERE it departs changed). On refusal we revert to the last-stored value.
export function repoRow(card) {
  var wrap = el("div", "tc-lo-repo");
  wrap.appendChild(el("span", "tc-lo-repo-ic", "📁"));
  var inp = el("input", "tc-repo-inp");
  inp.type = "text";
  inp.value = card.repo_path || "";
  // On DESIGNING the field is optional (seal enforces later); say so.
  inp.placeholder = card.status === "designing"
    ? "repo path… (~/…) — optional here, needed to seal"
    : "repo path… (~/…)";
  inp.setAttribute("aria-label", "repo path");
  inp.spellcheck = false;
  inp.addEventListener("keydown", function (e) { if (e.key === "Enter") inp.blur(); });
  inp.addEventListener("blur", function () {
    var v = inp.value.trim();
    if (v === (card.repo_path || "")) return;
    post("/api/train/card/" + card.slug + "/update", { repo_path: v })
      .then(refresh)
      .catch(function (e) { toast("Save failed: " + e.message); inp.value = card.repo_path || ""; });
  });
  wrap.appendChild(inp);
  return wrap;
}

// 🏷 SHORT NAME input — the label the card wears in the rail yard's narrow lane cards
// ("07b · Archive readers": code on top, the rest below). Optional; empty = the full title.
// Shown only when the server knows the field (STATE.short_title_max), so a page served by an
// older process simply leaves it out. Cosmetic: it never unseals and works in any column.
export function shortRow(card) {
  var max = STATE.short_title_max;
  if (typeof max !== "number" || max < 1) return null;
  var wrap = el("div", "tc-short");
  var id = "tc-short-" + card.slug;
  var lab = el("label", null, "Short name");
  lab.htmlFor = id;
  var inp = el("input");
  inp.id = id; inp.type = "text"; inp.maxLength = max; inp.spellcheck = false;
  inp.value = card.short_title || "";
  inp.placeholder = "optional — e.g. 07b · Archive readers";
  inp.addEventListener("keydown", function (e) { if (e.key === "Enter") inp.blur(); });
  inp.addEventListener("blur", function () {
    var v = inp.value.trim();
    if (v === (card.short_title || "")) return;
    post("/api/train/card/" + card.slug + "/update", { short_title: v })
      .then(function (d) { card.short_title = d.card.short_title; refresh(); })
      .catch(function (e) { toast("Save failed: " + e.message); inp.value = card.short_title || ""; });
  });
  wrap.appendChild(lab);
  wrap.appendChild(inp);
  return wrap;
}

export function loadoutEditor(card) {
  var wrap = el("div", "tc-loadout");
  var grid = el("div", "tc-lo-grid");
  grid.appendChild(el("span", "tc-lo-h", ""));
  grid.appendChild(el("span", "tc-lo-h", "Agent"));
  grid.appendChild(el("span", "tc-lo-h", "Model"));
  grid.appendChild(el("span", "tc-lo-h", "Reasoning"));
  // the three roles, then the OPTIONAL second coder's row right under CO's (always offered here)
  var rows = STATE.role_keys.slice();
  optionalKeys().forEach(function (k) {
    var at = k === "CO2" ? rows.indexOf("CO") : -1;
    rows.splice(at >= 0 ? at + 1 : rows.length, 0, k);
  });
  rows.forEach(function (role) {
    var lo = card.loadout[role] || null;
    var agent = lo ? lo.agent : "";
    var optional = optionalKeys().indexOf(role) >= 0;
    var lbl = el("span", "tc-lo-role" + (optional ? " tc-lo-opt" : ""), role);
    if (optional) lbl.title = "optional second coder — the auditor can switch the run to it";
    grid.appendChild(lbl);
    grid.appendChild(loSelect(card, role, "agent", STATE.agents || []));
    grid.appendChild(loSelect(card, role, "model", agentOpts(agent, "models")));
    grid.appendChild(loSelect(card, role, "effort",
      agentEfforts(agent, lo ? lo.model : "")));
    if (role === "CO2" && lo && switchAfter(card) != null) grid.appendChild(switchAfterRow(card));
  });
  wrap.appendChild(grid);
  loadoutWarnings(card).forEach(function (w) {
    wrap.appendChild(el("div", "tc-lo-warn", "⚠ " + w));
  });

  // live resolved launch sequence (always visible in the fitting yard)
  var seq = el("div", "tc-lo-seq");
  seq.appendChild(el("div", "tc-lo-seq-lbl", "launch sequence (resolved)"));
  seatKeys(card).forEach(function (role) { seq.appendChild(seqRow(role, card.loadout[role], card)); });
  wrap.appendChild(seq);

  // 📁 repo path (above the seal) + 🎫 track (next to the seal area) — both edited in
  // LOADOUT only; sealed/on-rails+ show them read-only (see loadoutReadonly + the chip).
  wrap.appendChild(repoRow(card));
  wrap.appendChild(trackRow(card));

  // seal row: [✓ LOADOUT COMPLETE] gate, or the sealed badge + edit-to-unseal
  var sealRow = el("div", "tc-seal-row");
  if (card.sealed) {
    sealRow.appendChild(el("span", "tc-sealed-badge", "🔒 loadout sealed"));
    sealRow.appendChild(el("span", "tc-sealed-hint", "drag to On Rails →"));
    var edit = el("button", "tc-unseal", "edit"); edit.type = "button";
    edit.title = "unseal to change the fitting";
    edit.addEventListener("click", function () {
      post("/api/train/card/" + card.slug + "/update", { sealed: false })
        .then(refresh).catch(function (e) { toast("Save failed: " + e.message); });
    });
    sealRow.appendChild(edit);
  } else {
    var seal = el("button", "btn tc-seal", "✓ Loadout Complete"); seal.type = "button";
    seal.title = "seal this fitting so the card can drag onto the rails (needs a real 📁 repo path)";
    seal.addEventListener("click", function () {
      post("/api/train/card/" + card.slug + "/update", { sealed: true })
        // the seal gate's 400 text is the message ("📁 repo path required…" / "not
        // found…") — show it verbatim so the human knows exactly why it refused. A ⚠ warning
        // (CO2 = AU's agent:model) seals anyway and says so.
        .then(function (d) {
          (d && d.warnings || []).forEach(function (w) { toast("⚠ sealed — " + w, 6000); });
          return refresh();
        }).catch(function (e) { toast(e.message); });
    });
    sealRow.appendChild(seal);
  }
  wrap.appendChild(sealRow);
  return wrap;
}

// An agent's name in its own CLI colour — the --agent-<name> tokens in app.css, one per CLI.
var AGENT_COLOURS = ["claude", "codex", "opencode", "antigravity", "hermes", "grok", "kimi", "qwen", "wavefront"];
export function agentName(agent, cls) {
  var s = el("span", (cls ? cls + " " : "") + "tc-agent", agent);
  if (AGENT_COLOURS.indexOf(agent) >= 0) s.classList.add("tc-agent-" + agent);
  return s;
}

// read-only loadout summary (ON RAILS and beyond — what departs, not editable)
export function loadoutReadonly(card) {
  var wrap = el("div", "tc-lo-ro");
  // 📁 where the crew works — the sealed repo path, shown read-only (pull back to change).
  if (card.repo_path) {
    var repo = el("div", "tc-lo-ro-repo");
    repo.appendChild(el("span", "ic", "📁"));
    repo.appendChild(el("span", "p", card.repo_path));
    wrap.appendChild(repo);
  }
  seatKeys(card).forEach(function (role) {
    var lo = card.loadout[role] || {};
    var row = el("div", "tc-lo-ro-row");
    row.appendChild(el("span", "r", role));
    row.appendChild(agentName(lo.agent, "a"));
    row.appendChild(el("span", lo.model === AUTO() ? "auto" : "mm", lo.model));
    row.appendChild(el("span", lo.effort === AUTO() ? "auto" : "mm", lo.effort));
    wrap.appendChild(row);
    if (role === "CO2" && switchAfterText(card)) {
      var after = el("div", "tc-lo-ro-row");
      after.appendChild(el("span", "r", ""));
      after.appendChild(el("span", null, switchAfterText(card)));
      wrap.appendChild(after);
    }
  });
  return wrap;
}

// collapsible launch-sequence block (read-only cards past the fitting yard)
export function launchBlock(card) {
  var block = el("div", "tc-launch");
  if (expanded[card.slug]) block.classList.add("open");
  var tog = el("button", "tc-launch-toggle");
  tog.type = "button";
  tog.appendChild(el("span", "caret", "▶"));
  tog.appendChild(el("span", null, "launch sequence"));
  tog.addEventListener("click", function () {
    var open = block.classList.toggle("open");
    if (open) expanded[card.slug] = true; else delete expanded[card.slug];
  });
  block.appendChild(tog);
  var body = el("div", "tc-launch-body");
  seatKeys(card).forEach(function (role) { body.appendChild(seqRow(role, card.loadout[role] || {}, card)); });
  block.appendChild(body);
  return block;
}

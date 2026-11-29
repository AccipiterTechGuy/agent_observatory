"""The real /crew page, driven in a real browser: the card's core rules as BEHAVIOUR.

The narrower harnesses beside this file use their own markup and styles, so a mutation audit could
break "closed on load", the strict scenario sync, the header badges or the arena toggle and leave
them all green. This renders the REAL templates/crew.html over the REAL static/app.css, crew.js and
crew_prompt_boxes.js, with only the network faked, then clicks through the page and reads computed
styles. It writes nothing: the fake API records POSTs and never reaches a store.
"""
from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest

_ROOT = Path(__file__).resolve().parent.parent

_FAKE_API = r"""
<script>
window.__errors = [];
window.addEventListener("error", function (e) { window.__errors.push(String(e.message)); });
window.addEventListener("unhandledrejection", function (e) { window.__errors.push(String(e.reason)); });
try { localStorage.setItem("crew_prompt_boxes_open", "1"); } catch (_) {}   // left open last time
var QUERY = new URLSearchParams(location.search);
function preset(code, label, engine, order, topology, dyn) {
  return { code: code, label: label, engine: engine, order: order, min_agents: order.length,
           topology: topology || "linear", dynamic_roles: !!dyn };
}
var PRESETS = [
  preset("S1", "Pair", "A", ["CO", "AU"]), preset("S2", "Research", "A", ["RS", "CO", "AU"]),
  preset("S3", "Plan Code Test", "A", ["PL", "CO", "TE"]), preset("S4", "Gates", "A", ["CO", "TE", "AU", "SU"]),
  preset("S5", "Full Pipeline", "A", ["PL", "CO", "PO", "TE", "AU"]),
  preset("S6", "SDLC", "A", ["PL", "CO", "PO", "TE", "AU", "IN", "DO", "SU"]),
  preset("S7", "Linear Pipeline", "C", ["CO", "TE", "AU", "SU"]),
  preset("R8", "Research Pair", "R", ["RS", "RS"], "research"),
  preset("R9", "Research Swarm", "R", ["RS", "RS", "SY"], "research", true),
];
function boxesPayload() {
  return { ok: true, max_chars: 8000, presets: PRESETS.filter(function (p) { return p.code[0] === "S"; }).map(function (p) {
    var uniq = p.order.filter(function (c, i) { return p.order.indexOf(c) === i; });
    return { code: p.code, label: p.label, wired: true, boxes: uniq.map(function (c) {
      return { slot: c, title: c, body: "body " + p.code + " " + c, default: "default", served_when: c === "RS" ? "when a long condition applies" : "" };
    }) };
  }) };
}
function robot(id, kind, state, ai) {
  return { pane_id: id, agent_kind: kind, command: kind, state: state, is_ai: ai !== false, claimed: false,
           visual_state: "idle", media: { photo_url: "", video_url: null } };
}
var ROBOTS = QUERY.get("empty") ? [] : [
  robot("aaaa00000001", "claude", "PROCESSING"), robot("aaaa00000002", "kimi", "WAITING"),
  robot("aaaa00000003", "shell", "ASKING", false), robot("aaaa00000004", "newcli", "IDLE"),
];
var realFetch = window.fetch;
window.__posts = [];
window.fetch = function (url, opts) {
  var s = String(url).split("?")[0], body = {};
  if (opts && opts.method === "POST") window.__posts.push({ url: s, body: JSON.parse(opts.body || "null") });
  if (s === "/api/crew/presets") body = { presets: PRESETS, default: "S5" };
  else if (s === "/api/crew/roster") body = { robots: ROBOTS };
  else if (s === "/api/crew/prompt_boxes") body = boxesPayload();
  else if (s === "/api/terminals") body = { terminals: [] };
  else if (s === "/api/crew") body = { crews: [], ok: false, error: "fake api: no crew" };
  var delay = (s === "/api/crew/prompt_boxes" && QUERY.get("slow")) ? 400 : 0;
  return new Promise(function (resolve) { setTimeout(function () {
    resolve({ ok: true, status: 200, json: function () { return Promise.resolve(body); },
              text: function () { return Promise.resolve(JSON.stringify(body)); } });
  }, delay); });
};
</script>
"""

_DRIVER = r"""
<pre id="results">{"error":"driver did not finish"}</pre>
<script>
function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
function $(id) { return document.getElementById(id); }
function shown(e) { return !!e && e.offsetParent !== null && getComputedStyle(e).display !== "none"; }
function rows() { return Array.prototype.slice.call(document.querySelectorAll(".cpb-preset")); }
function codes(pred) { return rows().filter(pred).map(function (r) { return r.dataset.preset; }); }
function scope() {
  var m = $("cpb-master");
  return {
    master_display: getComputedStyle(m).display, master_height: m.getBoundingClientRect().height,
    aria: $("cpb-toggle").getAttribute("aria-expanded"),
    visible: codes(shown), open: codes(function (r) { return r.classList.contains("open"); }),
    active: codes(function (r) { return r.classList.contains("active-preset-row"); }),
    badge: $("pt-quick-badge").textContent, chip: $("cpb-active-chip").textContent,
    focused_label: $("scope-btn-active").textContent, all_on: $("scope-btn-all").classList.contains("active"),
    hint: (document.querySelector(".cpb-norow") || {}).textContent || "",
  };
}
function pick(code) {
  var sel = $("preset"); sel.value = code; sel.dispatchEvent(new Event("change", { bubbles: true }));
}
function card(i) { return document.querySelectorAll(".crew-bot")[i]; }
async function run() {
  var out = {};
  await wait(500);
  out.on_load = scope();
  out.gap = document.querySelector(".crew-sec-head").getBoundingClientRect().top - document.querySelector(".crew-controls").getBoundingClientRect().bottom;
  out.count = $("roster-count").textContent;
  out.count_display = getComputedStyle($("roster-count")).display;
  if (new URLSearchParams(location.search).get("slow")) {
    $("cpb-toggle").click(); await wait(50);
    out.hint_during_fetch = (document.querySelector(".cpb-norow") || {}).textContent || "";
    $("scope-btn-all").click(); await wait(800);
    out.all_during_fetch = scope();
    $("results").textContent = JSON.stringify(out); return;
  }
  if (new URLSearchParams(location.search).get("empty")) { $("results").textContent = JSON.stringify(out); return; }

  out.pills = [0, 1, 2].map(function (i) { return card(i).querySelector(".cb-state-pill").textContent; });
  out.numbers = [0, 1, 2].map(function (i) { return card(i).querySelector(".cb-num").textContent; });
  out.dots = [0, 1, 2].map(function (i) { return getComputedStyle(card(i).querySelector(".cb-kind"), "::before").backgroundColor; });
  out.tokens = ["claude", "kimi", "wavefront"].map(function (n) {
    var d = document.createElement("div"); d.style.color = "var(--agent-" + n + ")"; document.body.appendChild(d);
    var c = getComputedStyle(d).color; d.remove(); return c;
  });
  out.unknown_dot = getComputedStyle(card(3).querySelector(".cb-kind"), "::before").backgroundColor;
  out.arrows = document.querySelectorAll("#slots .slot-arrow").length;

  // arena toggle
  out.arena = [getComputedStyle($("row-box")).display];
  $("btn-toggle-arena").click(); await wait(20); out.arena.push(getComputedStyle($("row-box")).display);
  $("btn-toggle-arena").click(); await wait(20); out.arena.push(getComputedStyle($("row-box")).display);

  // the drawer: opens focused on the active preset, multi-column
  $("cpb-toggle").click(); await wait(300);
  out.opened = scope();
  out.grid_columns = getComputedStyle(document.querySelector('.cpb-preset[data-preset="S5"] .cpb-boxes')).gridTemplateColumns.split(" ").length;
  out.head_wrap = getComputedStyle(document.querySelector('.cpb-preset[data-preset="S5"] .cpb-box-head')).flexWrap;

  // strict scenario sync
  out.sync = {};
  for (const code of ["S1", "S2", "S3"]) { pick(code); await wait(40); out.sync[code] = scope(); }
  out.when_title = (document.querySelector('.cpb-preset[data-preset="S2"] .cpb-when') || {}).title;
  pick("S7"); await wait(40); out.s7 = scope();
  pick("R8"); await wait(40); out.r8 = scope();
  out.r8_arena_button = shown($("btn-toggle-arena"));

  // the help popover must be readable even over a drawer with no row in it
  document.querySelector(".cpb-help-summary").click(); await wait(40);
  var pop = document.querySelector(".cpb-note-popover").getBoundingClientRect();
  var hit = document.elementFromPoint(pop.left + pop.width / 2, pop.bottom - 4);
  out.popover_bottom_is_popover = !!(hit && hit.closest(".cpb-note-popover"));
  document.querySelector(".cpb-help-summary").click(); await wait(20);

  pick("R9"); await wait(40);
  out.r9_before = $("pt-quick-badge").textContent;
  Array.prototype.slice.call(document.querySelectorAll("#slots .slot-add"))[0].click(); await wait(20);
  out.r9_after = $("pt-quick-badge").textContent;

  // All Presets, then a preset change snaps back to Focused
  pick("S5"); await wait(40);
  $("scope-btn-all").click(); await wait(40); out.all = scope();
  out.all_label = $("scope-btn-all").textContent;
  pick("S4"); await wait(40); out.back_to_focused = scope();

  // a click on a preset row hidden by Focused scope escapes to All and shows its body
  pick("S5"); await wait(40);
  document.querySelector('.cpb-preset[data-preset="S1"] .cpb-preset-toggle').click(); await wait(40);
  out.hidden_toggle = scope();
  out.hidden_toggle_body = getComputedStyle(document.querySelector('.cpb-preset[data-preset="S1"] .cpb-preset-body')).display;

  // closing and reopening from All Presets comes back Focused on the active preset
  $("cpb-toggle").click(); await wait(40); $("cpb-toggle").click(); await wait(300);
  out.reopened = scope();

  // the custom brief's form controls keep the deck's look
  pick("S5"); await wait(40);
  card(0).click(); await wait(20); document.querySelectorAll("#slots .slot")[0].click(); await wait(40);
  document.querySelector("#slots .slot-edit").click(); await wait(60);
  var segs = document.querySelectorAll("#brief-pop-host .seg-btn");
  segs[1].click(); await wait(40);
  var ta = document.querySelector("#brief-pop-host textarea");
  out.brief_textarea = ta ? { height: ta.getBoundingClientRect().height, bg: getComputedStyle(ta).backgroundColor, color: getComputedStyle(ta).color } : null;
  var btn = document.querySelector("#brief-pop-host .btn");
  out.brief_button_px = btn ? getComputedStyle(btn).fontSize : "";

  document.querySelector("#brief-pop-host .btn:last-child").click(); await wait(20);   // Close

  // assign and unassign, every door the card keeps
  function slotText(i) { return document.querySelectorAll("#slots .slot")[i].textContent; }
  pick("S1"); await wait(40);
  out.assign = {};
  card(0).click(); await wait(10); document.querySelectorAll("#slots .slot")[0].click(); await wait(20);
  out.assign.robot_then_slot = slotText(0).indexOf("#aaaa00") >= 0 && card(0).classList.contains("assigned");
  out.assign.badge = card(0).querySelector(".cb-role") ? card(0).querySelector(".cb-role").textContent : "";
  card(0).click(); await wait(20);
  out.assign.robot_unassigns = slotText(0).indexOf("#aaaa00") < 0 && !card(0).classList.contains("assigned");
  document.querySelectorAll("#slots .slot")[1].click(); await wait(10); card(1).click(); await wait(20);
  out.assign.slot_then_robot = slotText(1).indexOf("#aaaa00") >= 0;
  document.querySelectorAll("#slots .slot")[1].querySelector(".slot-x").click(); await wait(20);
  out.assign.x_unassigns = slotText(1).indexOf("#aaaa00") < 0;

  // only a visible arena path is sent with the crew
  card(0).click(); await wait(10); document.querySelectorAll("#slots .slot")[0].click(); await wait(10);
  card(1).click(); await wait(10); document.querySelectorAll("#slots .slot")[1].click(); await wait(10);
  $("goal").value = "g"; $("goal").dispatchEvent(new Event("input", { bubbles: true }));
  $("btn-toggle-arena").click(); await wait(10); $("box").value = "/tmp/arena"; $("btn-toggle-arena").click(); await wait(10);
  out.send_visible = shown($("send-pair")) && !$("send-pair").disabled;
  window.__posts.length = 0; $("send-pair").click(); await wait(40);
  out.box_when_collapsed = (window.__posts.filter(function (p) { return p.url === "/api/crew"; })[0] || {}).body;
  card(0).click(); await wait(10); document.querySelectorAll("#slots .slot")[0].click(); await wait(10);
  $("btn-toggle-arena").click(); await wait(10);
  window.__posts.length = 0; $("send-pair").disabled = false; $("send-pair").click(); await wait(40);
  out.box_when_open = (window.__posts.filter(function (p) { return p.url === "/api/crew"; })[0] || {}).body;
  $("btn-toggle-arena").click(); await wait(10);
  pick("S5"); await wait(40);

  // the obsidian contract, read from the real styles
  var stage = card(0).querySelector(".bot-stage"), img = card(0).querySelector(".bot-img");
  out.obsidian = { card: getComputedStyle(card(0)).backgroundImage, stage: getComputedStyle(stage).backgroundColor,
                   blend: getComputedStyle(img).mixBlendMode };

  // closes again
  $("cpb-toggle").click(); await wait(40); out.closed = scope();
  out.errors = window.__errors;
  $("results").textContent = JSON.stringify(out);
}
run().catch(function (e) { $("results").textContent = JSON.stringify({ error: String(e && e.stack || e) }); });
</script>
"""


def _render(tmp_path: Path) -> Path:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(_ROOT / "templates")))
    env.globals["space_hub_present"] = lambda: False
    env.globals["gamecraft_foundry_present"] = lambda: False
    page = env.get_template("crew.html").render(asset_v="test", poll_s=1)
    static = (_ROOT / "static").as_uri()
    page = re.sub(r'(src|href)="/static/([^"?]+)(\?[^"]*)?"', lambda m: f'{m[1]}="{static}/{m[2]}"', page)
    # The fake API goes in before the first script, so every page script sees it from the start.
    page = page.replace("</head>", _FAKE_API + "</head>", 1).replace("</body>", _DRIVER + "</body>", 1)
    target = tmp_path / "crew.html"
    target.write_text(page, encoding="utf-8")
    return target


def _drive(target: Path, query: str = "") -> dict:
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("no chrome/chromium to drive the page")
    out = subprocess.run(
        [chrome, "--headless", "--disable-gpu", "--no-sandbox", "--allow-file-access-from-files",
         "--window-size=1920,1080", "--dump-dom", "--virtual-time-budget=15000", target.as_uri() + query],
        capture_output=True, text=True, timeout=120, encoding="utf-8")
    assert out.returncode == 0, out.stderr[:600]
    m = re.search(r'<pre id="results">(.*?)</pre>', out.stdout, re.S)
    assert m, f"driver produced no results:\n{out.stdout[-800:]}"
    data = json.loads(html.unescape(m.group(1)))
    assert "error" not in data, data.get("error")
    return data


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    return _render(tmp_path_factory.mktemp("crew_page"))


@pytest.fixture(scope="module")
def ui(page):
    return _drive(page)


def test_the_drawer_is_closed_on_load_even_if_it_was_left_open(ui):
    s = ui["on_load"]
    assert (s["master_display"], s["master_height"], s["aria"]) == ("none", 0, "false")
    assert ui["gap"] == 20     # nothing between the deck and CHOOSE YOUR CREW but the page gap


def test_opening_focuses_the_active_preset_in_a_multi_column_grid(ui):
    s = ui["opened"]
    assert s["master_display"] == "block" and s["aria"] == "true"
    assert s["visible"] == s["open"] == s["active"] == ["S5"]
    assert ui["grid_columns"] > 1
    assert ui["head_wrap"] == "nowrap"


@pytest.mark.parametrize("code,roles", [("S1", 2), ("S2", 3), ("S3", 3)])
def test_a_scenario_switch_leaves_strictly_the_new_preset(ui, code, roles):
    s = ui["sync"][code]
    assert s["visible"] == s["open"] == s["active"] == [code]
    assert s["badge"] == f"{code} · {roles} roles"
    assert code in s["chip"] and s["focused_label"] == f"Focused: {code} (Active)"


def test_s7_has_its_own_row_and_only_r8_r9_have_the_hint(ui):
    assert ui["s7"]["visible"] == ["S7"] and ui["s7"]["hint"] == ""
    assert ui["r8"]["visible"] == []
    assert ui["r8"]["hint"] == "R8 has no prompt boxes in this drawer"


def test_all_presets_shows_seven_and_a_preset_change_snaps_back(ui):
    assert ui["all_label"] == "All Presets (S1–S7)"
    assert ui["all"]["visible"] == ["S1", "S2", "S3", "S4", "S5", "S6", "S7"] and ui["all"]["all_on"]
    assert ui["back_to_focused"]["visible"] == ["S4"] and not ui["back_to_focused"]["all_on"]


def test_a_hidden_preset_toggle_escapes_focused_scope(ui):
    s = ui["hidden_toggle"]
    assert s["all_on"] and "S1" in s["visible"] and len(s["visible"]) == 7
    assert s["active"] == ["S5"]
    assert ui["hidden_toggle_body"] == "block"


def test_reopening_after_all_presets_focuses_the_active_preset_again(ui):
    s = ui["reopened"]
    assert s["visible"] == s["open"] == s["active"] == ["S5"] and not s["all_on"]


def test_the_toggle_closes_the_drawer(ui):
    assert (ui["closed"]["master_display"], ui["closed"]["aria"]) == ("none", "false")


def test_a_click_on_all_presets_during_the_fetch_is_not_undone(page):
    data = _drive(page, "?slow=1")
    assert data["hint_during_fetch"] == ""     # S5 has boxes; they just have not arrived yet
    s = data["all_during_fetch"]
    assert s["all_on"] and s["visible"] == ["S1", "S2", "S3", "S4", "S5", "S6", "S7"]


def test_roster_pills_numbers_and_each_kinds_own_colour(ui):
    assert ui["pills"] == ["WORKING", "IDLE", "ASKING"]
    assert ui["numbers"] == ["#1", "#2", "#3"]
    assert ui["dots"] == ui["tokens"]      # claude, kimi, shell each get their own token
    assert ui["unknown_dot"] != ui["tokens"][0]   # a kind with no token is not painted as Claude
    assert ui["arrows"] == 4               # S5's five slots
    assert ui["count"].lower() == "4 units"


def test_an_empty_roster_draws_no_count_pill(page):
    data = _drive(page, "?empty=1")
    assert data["count"] == "" and data["count_display"] == "none"


def test_the_arena_row_toggles_and_a_research_preset_has_no_button(ui):
    assert ui["arena"] == ["none", "block", "none"]
    assert ui["r8_arena_button"] is False


def test_the_help_popover_is_readable_over_an_empty_drawer(ui):
    assert ui["popover_bottom_is_popover"] is True


def test_the_prompt_badge_follows_an_added_researcher(ui):
    assert (ui["r9_before"], ui["r9_after"]) == ("R9 · 3 roles", "R9 · 4 roles")


def test_a_truncated_served_when_keeps_its_whole_text_on_hover(ui):
    assert ui["when_title"] == "when a long condition applies"


def test_the_custom_brief_keeps_the_decks_form_controls(ui):
    ta = ui["brief_textarea"]
    assert ta["height"] >= 120
    assert ta["bg"] != "rgb(255, 255, 255)" and ta["color"] != "rgb(0, 0, 0)"
    assert ui["brief_button_px"] == "13px"


def test_every_assign_and_unassign_door_still_works(ui):
    assert ui["assign"] == {"robot_then_slot": True, "badge": "CO", "robot_unassigns": True,
                            "slot_then_robot": True, "x_unassigns": True}


def test_only_a_visible_arena_path_rides_with_the_crew(ui):
    assert ui["send_visible"] is True
    assert "box" not in ui["box_when_collapsed"]
    assert ui["box_when_open"]["box"] == "/tmp/arena"


def test_the_obsidian_roster_contract(ui):
    assert ui["obsidian"]["stage"] == "rgb(2, 7, 15)"
    assert "rgb(2, 7, 15) 0%" in ui["obsidian"]["card"] and "rgb(6, 13, 26) 100%" in ui["obsidian"]["card"]
    assert ui["obsidian"]["blend"] == "lighten"


def test_no_page_script_threw(ui):
    assert ui["errors"] == []

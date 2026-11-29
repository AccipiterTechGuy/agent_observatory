"""The /train RAIL YARD (2026-10-02) — the server half of the lanes UI.

ON RAILS + IN PROGRESS render as lane columns (static/train/lanes.js `laneColumn`). This file covers what the
page reads from the server and what it writes back:

* 🏷 ``short_title`` — the optional label a card wears in the narrow lane cards (store
  normalize + update, the API route, ``trainctl short``). A label-only edit must not restamp
  ``updated_at``, which the page reads as a running card's elapsed clock.
* 🛤 ``lanes_supported`` — how many lane lamps set the real lane count (the rest only preview).
  3 since the "Crew Train lanes" card taught the engine to run a train per lane.
* 🚂 ``current_role`` — the step a running card is on, read from its run.json panes.
* the lane photos + the script that rebuilds them.

Every write goes to tmp dirs (train store, run dirs, operator settings) — no live board file
is touched, and the TestClient is never entered as a context manager (no lifespan, so no
autofeed tick and no orphan sweep).
"""
from __future__ import annotations

import importlib
import io
import json
import shutil
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import train_store as ts

_ROOT = Path(__file__).resolve().parent.parent

# The board is ES modules under static/train/ (entry static/train.js); the ✏ role prompts panel
# and the AUTO-FEED top bar are their own scripts. The tests read them as one text.
_TRAIN_SOURCES = [_ROOT / "static" / "train.js", *sorted((_ROOT / "static" / "train").glob("*.js")),
                  _ROOT / "static" / "train_prompts.js", _ROOT / "static" / "train_topbar.js"]


def _train_js():
    return "\n".join(p.read_text(encoding="utf-8") for p in _TRAIN_SOURCES)

_CFG = {
    "agents": {
        "claude": {"setup_template": ["/model {model}", "/effort {effort}"],
                   "models": ["opus", "sonnet"], "efforts": ["low", "high"]},
        "codex": {"setup_template": ["/model {model}", "/effort {effort}"],
                  "models": ["gpt-5.5"], "efforts": ["low", "high"]},
    },
    "role_defaults": {
        "SU": {"agent": "claude", "model": "opus", "effort": "high"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    },
}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "operator_settings.yaml"))
    importlib.reload(ts)
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    (tmp_path / "train" / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    yield ts


@pytest.fixture
def client(store):
    import app as appmod
    return TestClient(appmod.app)     # NOT a context manager → no lifespan, no autofeed


# ------------------------------------------------------------------ 🏷 short_title (store)
def test_new_card_has_an_empty_short_title(store):
    assert store.create_card(title="Parquet 07b remaining archive readers")["short_title"] == ""


def test_short_title_set_strip_and_clear(store):
    slug = store.create_card(title="Parquet 07b remaining archive readers")["slug"]
    assert store.update_card(slug, short_title="  07b · Archive readers ")["short_title"] == "07b · Archive readers"
    assert store.update_card(slug, short_title="")["short_title"] == ""
    store.update_card(slug, short_title="07b")
    assert store.update_card(slug, short_title=None)["short_title"] == ""


def test_short_title_cap_is_characters_not_bytes(store):
    slug = store.create_card(title="x")["slug"]
    exact = "07b · " + "a" * (store.MAX_SHORT_TITLE_LEN - 6)          # '·' is 2 bytes in UTF-8
    assert len(exact) == store.MAX_SHORT_TITLE_LEN
    assert store.update_card(slug, short_title=exact)["short_title"] == exact
    with pytest.raises(store.InvalidField):
        store.update_card(slug, short_title=exact + "b")


def test_short_title_must_be_a_string(store):
    slug = store.create_card(title="x")["slug"]
    with pytest.raises(store.InvalidField):
        store.update_card(slug, short_title=7)


def test_label_only_edit_keeps_updated_at(store):
    slug = store.create_card(title="x")["slug"]
    before = store.read_card(slug)["updated_at"]
    after = store.update_card(slug, short_title="07b · Readers")["updated_at"]
    assert after == before                       # the elapsed clock is not reset


def test_other_edits_still_stamp_updated_at(store, monkeypatch):
    slug = store.create_card(title="x")["slug"]
    monkeypatch.setattr(store, "_now_iso", lambda: "2099-01-01T00:00:00+00:00")
    assert store.update_card(slug, title="y", short_title="y")["updated_at"] == "2099-01-01T00:00:00+00:00"


def test_short_title_survives_a_running_card(store, tmp_path):
    """Cosmetic, so it is NOT frozen like the fitting: a card on the rails or in progress can be
    relabelled without being pulled back (pulling back would unseal it)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    slug = store.create_card(title="x")["slug"]
    store.update_card(slug, repo_path=str(repo), sealed=True)
    store.move_card(slug, status="on_rails")
    assert store.update_card(slug, short_title="07b")["short_title"] == "07b"
    assert store.read_card(slug)["sealed"] is True


def test_normalize_tolerates_odd_on_disk_values(store, tmp_path):
    slug = store.create_card(title="x")["slug"]
    path = tmp_path / "train" / "cards" / f"{slug}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["short_title"] = ["not", "a", "string"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert store.read_card(slug)["short_title"] == ""
    raw["short_title"] = "y" * 100
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert store.read_card(slug)["short_title"] == "y" * store.MAX_SHORT_TITLE_LEN


def test_describe_reports_the_yard_fields(store):
    d = store.describe()
    assert d["short_title_max"] == store.MAX_SHORT_TITLE_LEN
    assert d["lanes_supported"] == 3             # the engine runs a train per lane, up to 3


# ------------------------------------------------------------------ API
def test_update_route_accepts_short_title(client, store):
    slug = store.create_card(title="Parquet 08 archive repair maintenance tools")["slug"]
    r = client.post(f"/api/train/card/{slug}/update", json={"short_title": "08 · Repair tools"})
    assert r.status_code == 200 and r.json()["card"]["short_title"] == "08 · Repair tools"
    r = client.post(f"/api/train/card/{slug}/update", json={"short_title": "z" * 40})
    assert r.status_code == 400 and "short name" in r.json()["error"]


def _in_progress_card(store, tmp_path, run_id):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    slug = store.create_card(title="running " + run_id)["slug"]
    store.update_card(slug, repo_path=str(repo), sealed=True)
    store.move_card(slug, status="on_rails")
    store.move_card(slug, status="in_progress", by="engine")
    store.update_card(slug, crew_id=run_id)
    return slug


def _write_run(tmp_path, run_id, panes, closed=None):
    d = tmp_path / "train_runs" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps(
        {"run_id": run_id, "status": "running", "panes": panes, "panes_closed": closed or {}}),
        encoding="utf-8")


@pytest.fixture
def no_landing_probe(monkeypatch):
    """The state route asks the landing gate first, and the gate's self-heal stamps a pane
    ``panes_closed`` when ptyd has never heard of it — these fake pane ids included. Stub the
    gate so the test reads current_role off the run.json exactly as written. (Live, the panes
    are real and alive, so the role is read after the self-heal, which is the right order.)"""
    from conveyor_engine import landing
    monkeypatch.setattr(landing, "landing_hold", lambda *a, **k: None)


def test_state_carries_current_role_and_yard_fields(client, store, tmp_path, no_landing_probe):
    slug = _in_progress_card(store, tmp_path, "2026-10-02_0001")
    _write_run(tmp_path, "2026-10-02_0001", {"CO": "aa", "AU": "bb"})
    d = client.get("/api/train/state").json()
    assert d["lanes_supported"] == 3 and d["short_title_max"] == store.MAX_SHORT_TITLE_LEN
    card = [c for c in d["cards"] if c["slug"] == slug][0]
    assert card["current_role"] == "AU"


def test_state_current_role_without_a_run_is_empty(client, store, tmp_path, no_landing_probe):
    slug = _in_progress_card(store, tmp_path, "2026-10-02_0002")   # no run.json written
    card = [c for c in client.get("/api/train/state").json()["cards"] if c["slug"] == slug][0]
    assert card["current_role"] == ""


def test_current_role_is_the_newest_open_pane():
    from api.train import _current_role
    assert _current_role(None) == ""
    assert _current_role({"panes": {"CO": "a"}}) == "CO"
    assert _current_role({"panes": {"CO": "a", "AU": "b", "SU": "c"}}) == "SU"
    assert _current_role({"panes": {"CO": "a", "AU": "b"}, "panes_closed": {"AU": "t"}}) == "CO"
    assert _current_role({"panes": {"CO": "a"}, "panes_closed": {"CO": "t"}}) == ""
    assert _current_role({"panes": "garbage"}) == ""


# ------------------------------------------------------------------ trainctl short
@pytest.fixture
def cli(client, monkeypatch):
    import train_cli

    class _NoCtx:
        def __enter__(self):
            return client

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(train_cli, "_client", lambda *a, **k: _NoCtx())
    return train_cli


def _run(cli, argv):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def test_trainctl_short_sets_shows_and_clears(cli, store):
    slug = store.create_card(title="Parquet 09 integration validation cutover")["slug"]
    code, out, _ = _run(cli, ["short", slug, "09 · Validation cutover"])
    assert code == 0 and "09 · Validation cutover" in out
    code, out, _ = _run(cli, ["show", slug])
    assert code == 0 and "short:    09 · Validation cutover" in out
    code, out, _ = _run(cli, ["short", slug, ""])
    assert code == 0 and "cleared" in out
    assert store.read_card(slug)["short_title"] == ""


def test_trainctl_short_too_long_fails_loudly(cli, store):
    slug = store.create_card(title="x")["slug"]
    code, _, err = _run(cli, ["short", slug, "q" * 40])
    assert code != 0 and "short name" in err


def test_trainctl_stop_needs_yes_and_a_target(cli, store):
    """⏹ The CLI twin of the page's two stop buttons: --lane N (the ⓘ "Stop this train") or
    --all (the top bar's STOP) — never a bare stop, never without --yes."""
    code, _, err = _run(cli, ["stop", "--lane", "2"])
    assert code != 0 and "--yes" in err
    code, _, err = _run(cli, ["stop", "--yes"])
    assert code != 0 and "--lane N" in err
    code, _, err = _run(cli, ["stop", "--lane", "2", "--all", "--yes"])
    assert code != 0
    code, out, _ = _run(cli, ["stop", "--lane", "2", "--yes"])
    assert code == 0 and "no active run on lane 2" in out
    code, _, err = _run(cli, ["stop", "--card", "x", "--lane", "1", "--yes"])
    assert code != 0 and "--card SLUG" in err
    slug = store.create_card(title="an idea")["slug"]
    code, out, _ = _run(cli, ["stop", "--card", slug, "--yes"])       # ⛔ card's "Stop & clear"
    assert code == 0 and "no run to stop" in out


# ------------------------------------------------------------------ the page + its art
def test_lane_photos_exist_for_every_lane_count():
    lanes = _ROOT / "static" / "train_art" / "lanes"
    for kind in ("station", "travel"):
        for n in (1, 2, 3):
            f = lanes / f"{kind}_{n}.webp"
            assert f.is_file() and f.stat().st_size > 1000, f


def test_lane_script_sources_are_the_filed_originals():
    import importlib.util
    spec = importlib.util.spec_from_file_location("train_art_lanes", _ROOT / "scripts" / "train_art_lanes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)   # import only — main() is not run
    assert set(mod.LANES) == {f"{k}_{n}.webp" for k in ("station", "travel") for n in (1, 2, 3)}
    for source, _w, _b, _crop in mod.LANES.values():
        assert (mod.SRC / source).is_file(), source


def test_train_js_draws_the_yard_from_the_lane_photos():
    js = _train_js()
    assert "/static/train_art/lanes/" in js
    assert "lanes_supported" in js and "short_title_max" in js
    # In Progress is engine-owned: the running card is never draggable.
    run_card = js.split("function runCard", 1)[1].split("\n}\n", 1)[0]
    assert "draggable" not in run_card


def test_train_js_draws_a_lane_only_hold_on_its_own_lane():
    """With 2–3 lanes the board strip carries only holds that stop every lane (R2); a landing
    that holds just its own lane (R3) comes in lanes_state and is drawn on that lane, and a
    queued observatory restart (no countdown) still gets a strip."""
    js = _train_js()
    lane_hold = js.split("function laneHold", 1)[1].split("\n}\n", 1)[0]
    assert "lanes_state" in lane_hold and 'scope !== "all"' in lane_hold
    assert "savedLaneCount() <= 1" in lane_hold          # 1 lane: the board strip says it
    yard = js.split("function yardCol", 1)[1].split("\n}\n", 1)[0]
    assert "laneHoldEl(" in yard
    column = js.split("function laneColumn", 1)[1].split("\n}\n", 1)[0]
    assert "STATE.restart_pending" in column and "restartEl(" in column


def test_train_js_board_follows_the_engine_without_stealing_the_operators_hands():
    """The top bar's 8s poll hands each state to the board ("train:state"); the board re-draws
    only on an engine change and never while a field is focused or a card dragged. An open card
    drawer is not anchored to a card, so it re-draws WITH the board instead of blocking it."""
    js = _train_js()
    assert 'new CustomEvent("train:state"' in js and 'addEventListener("train:state"' in js
    hands = js.split("function busyHands", 1)[1].split("\n}\n", 1)[0]
    assert "INPUT|TEXTAREA|SELECT" in hands and ".dragging" in hands and "pop.slug" not in hands
    render = js.split("function render() {", 1)[1].split("\n}\n", 1)[0]
    assert "hidePop(" not in render and "if (pop.slug) renderDrawer();" in render


def test_train_js_card_drawer_has_card_spec_and_a_log_only_for_running_cards():
    """ⓘ opens a drawer with Card · Spec · Log tabs — Log only once the card runs (an ON RAILS
    card has no run to read); the same tabs sit on every lane card as a strip."""
    js = _train_js()
    drawer = js.split("function renderDrawer() {", 1)[1].split("\n}\n", 1)[0]
    assert '["card", "Card"' in drawer and '["spec", "Spec"' in drawer
    assert 'if (hasLog(card)) list.push(["log", "Log"' in drawer
    # the Log tab: any card with a train run behind it — running, shipped or blocked
    has = js.split("function hasLog(card) {", 1)[1].split("\n}\n", 1)[0]
    assert "in_progress|shipped|blocked" in has and "RUN_ID_RE.test(card.crew_id)" in has
    strip = js.split("function cardTabs(", 1)[1].split("\n}\n", 1)[0]
    assert 'if (card.status === "in_progress") list.push(["log", "≡", "Log"])' in strip
    # the run (log + run.json) comes from the existing read-only history route — no new endpoint
    assert 'fetch("/api/train/history/" + encodeURIComponent(rid)' in js
    # a running card's held state + reworks are read from its own log
    state = js.split("function runState(log) {", 1)[1].split("\n}\n", 1)[0]
    assert 'k === "held"' in state and "reworkCount(log)" in state


def test_train_js_designing_card_opens_its_spec_in_the_drawer():
    """✏️ A DESIGNING card carries a 📄 Spec tile + 📁 line, not a text box; both open the drawer,
    which writes the spec with format tools (plain Markdown) next to title, short name and repo."""
    js = _train_js()
    card = js.split("function cardEl(card, waiting) {", 1)[1].split("\n}\n", 1)[0]
    designing = card.split('// 📄 the spec tile', 1)[1].split("\n  }\n", 1)[0]
    assert "specTile(card)" in designing and "repoLine(card)" in designing and "textarea" not in designing
    drawer = js.split("function designDrawer(card) {", 1)[1].split("\n}\n", 1)[0]
    assert "shortRow(card)" in drawer and "repoRow(card)" in drawer and "formatTools(ta)" in drawer
    assert 'if (card.status === "designing") { designDrawer(card); return; }' in js
    assert 'popEl.classList.toggle("left", card.status === "designing")' in js     # opens on the left


def test_train_js_shipped_and_blocked_cards_say_it_once():
    """✅ A SHIPPED card is as small as a Designing card (📄 Spec + 📁); the merge, the run, the
    handoffs, the crew and the log are in its drawer. ⛔ A BLOCKED card keeps its loadout and adds
    a box naming the cause, who raised it and the supervisor's ruling. Neither repeats what the
    column says (no status chip), the blocked card does not repeat its crew as a chip, and the
    📄 tile says "Spec" — the card's title already names it."""
    js = _train_js()
    card = js.split("function cardEl(card, waiting) {", 1)[1].split("\n}\n", 1)[0]
    assert "if (!ended) chips.appendChild(el(\"span\", \"tc-chip st-\"" in card
    assert 'if (card.status !== "blocked") chips.appendChild(el("span", "tc-comp"' in card
    shipped = card.split('if (card.status === "shipped") {\n    c.appendChild(specTile', 1)[1].split("\n  }\n", 1)[0]
    assert "repoLine(card)" in shipped and "loadoutReadonly" not in shipped and "statusSlot" not in shipped
    blocked = card.split('if (card.status === "blocked") {\n    c.appendChild(blockBox', 1)[1].split("\n  }\n", 1)[0]
    assert "loadoutReadonly(card)" in blocked and "stopClearBtn(card)" in blocked and "textarea" not in blocked
    tile = js.split("function specTile(card) {", 1)[1].split("\n}\n", 1)[0]
    assert '"Write the spec" : "Spec"' in tile
    # a blocker can come from ANY role; only the supervisor's ADJUDICATION rules on it
    cause = js.split("function blockCause(card, R) {", 1)[1].split("\n}\n", 1)[0]
    assert 'e.role !== "system" && /^BLOCKER:/' in cause
    assert 'e.role === "supervisor"' in cause and "ADJUDICATION:\\s*(REAL|OVERRULED)" in cause
    assert "Stopped by operator" in cause


def test_train_js_agent_names_use_every_cli_colour():
    """An agent's name is drawn in its own CLI colour — every CLI the board offers, from the one
    set of --agent-<name> tokens in app.css (never a second hex, never just claude + codex)."""
    js = _train_js()
    css = (_ROOT / "static" / "train.css").read_text(encoding="utf-8")
    for agent in ("claude", "codex", "opencode", "antigravity", "hermes", "grok", "kimi", "qwen"):
        assert '"' + agent + '"' in js.split("var AGENT_COLOURS = [", 1)[1].split("]", 1)[0]
        assert ".tc-agent.tc-agent-" + agent in css and "var(--agent-" + agent in css


def test_train_js_spec_saving_is_safe():
    """✎ Autosave defaults ON (the switch is remembered per browser) with a Save button when off;
    every keystroke is kept as a local draft until the server confirms, a failed save keeps it and
    says so, closing the drawer never drops unsaved text, and leaving the page warns."""
    js = _train_js()
    assert 'lsGet("train.specAutosave") !== "off"' in js                      # default ON
    inp = js.split("function specInput(card, text) {", 1)[1].split("\n}\n", 1)[0]
    assert '"train.specDraft." + card.slug' in inp and "setTimeout(saveSpec, 1500)" in inp
    save = js.split("function saveSpec() {", 1)[1].split("\n}\n", 1)[0]
    ok, fail = save.split(".catch(", 1)
    assert 'lsSet("train.specDraft." + slug, null)' in ok                     # draft cleared only on success
    assert "specDraft" not in fail and "SPEC.err = true" in fail
    paint = js.split("function paintSave() {", 1)[1].split("\n}\n", 1)[0]
    assert "btn.hidden = autosaveOn() && !SPEC.err" in paint                  # Save button when autosave is off
    hide = js.split("function hidePop(returnFocus) {", 1)[1].split("\n}\n", 1)[0]
    assert "SPEC.dirty" in hide and "saveSpec()" in hide
    assert 'addEventListener("beforeunload"' in js


def test_train_js_drawer_can_be_stretched_and_remembers_it():
    """↔ The drawer's inner edge is a handle: drag to widen (long specs/logs), remembered per side
    in this browser, double-click resets; the width is a CSS variable the stylesheet clamps."""
    js = _train_js()
    assert 'el("div", "tdr-grip")' in js and '"train.drawerW." + drawerSide()' in js
    assert 'gripEl.addEventListener("dblclick", function () { setDrawerW(null, true); });' in js
    css = (_ROOT / "static" / "train.css").read_text(encoding="utf-8")
    assert "width: min(var(--tdr-w, 600px), 100vw)" in css


def test_train_js_drawer_drag_survives_a_board_poll():
    """A poll that brings an engine change mid-drag used to re-draw the drawer: the grip was
    re-attached (pointer capture lost), the width snapped back to the saved one and the page was
    left in .tdr-resizing. Now the board waits while the grip is held, the drawer re-draws when the
    drag ends, and every end of a drag (release, cancel, lost capture) ends it."""
    js = _train_js()
    hands = js.split("function busyHands", 1)[1].split("\n}\n", 1)[0]
    assert "tdr-resizing" in hands
    drawer = js.split("function renderDrawer() {", 1)[1].split("\n}\n", 1)[0]
    assert "if (resizing()) { pop.redraw = true; return; }" in drawer
    assert drawer.index("resizing()") < drawer.index("popEl.replaceChildren()")
    assert 'var ENDS = ["pointerup", "pointercancel", "lostpointercapture"];' in js
    grip = js.split('gripEl.addEventListener("pointerdown"', 1)[1].split("\n});\n", 1)[0]
    assert "ENDS.forEach" in grip and "if (pop.redraw) { pop.redraw = false; renderDrawer(); }" in grip


def test_train_js_spec_formatter_escapes_quotes_and_links_only_web_urls():
    js = _train_js()
    md = js.split("function mdRender(src) {", 1)[1].split("\n}\n", 1)[0]
    assert '.replace(/"/g, "&quot;")' in md and "https?:" in md


def test_train_js_departure_shows_a_landing_not_the_running_train_as_a_hold():
    """The engine's hold covers a RUNNING run too, but on the drawer that is just "lane busy";
    only a shipped run still landing (it has a countdown) is shown as the landing hold."""
    js = _train_js()
    dep = js.split("function departureSec(card, L) {", 1)[1].split("\n}\n", 1)[0]
    assert "h.seconds_left != null" in dep


def test_train_js_stop_buttons_say_what_they_stop():
    js = _train_js()
    # ⛔ card: "Stop & clear run" posts its card (halts a live BLOCKER run, ends a dead one)
    assert "⏹ Stop & clear run" in js and "{ card: card.slug }" in js
    assert '"STOP ALL ("' in js                                 # top bar, 2+ trains running
    acts = js.split("function popActions", 1)[1].split("\n}\n", 1)[0]
    assert "{ lane: L }" in acts and "The other lanes keep running" in acts


def test_train_js_blocked_card_has_the_operator_ruling_door():
    """⚖ A run HELD for the operator (2026-10-23: ⛔ "WAITING FOR OPERATOR: SEQUENCING RULING")
    could only be answered with `trainctl rule` in a shell — the ⛔ card had ⏹ Stop & clear and
    nothing else. The card now carries the page's rule / resume doors, chosen by run.json."""
    js = _train_js()
    panel = js.split("function rulePanel(card) {", 1)[1].split("\n}\n", 1)[0]
    assert '"/api/train/rule/" + card.slug' in panel and "{ text: text }" in panel
    assert '"/api/train/resume/" + card.slug' in panel          # an ENDED run: rule, then resume
    assert "⚖ Rule & continue" in panel and "▶ Resume run" in panel
    mode = js.split("function ruleMode(card) {", 1)[1].split("\n}\n", 1)[0]
    assert 'st === "held" || st === "blocked"' in mode
    blocked = js.split('if (card.status === "blocked") {', 1)[1].split("\n  }\n", 1)[0]
    assert "rulePanel(card)" in blocked
    # the repaint never replaces the panel under a half-typed ruling — only when its mode changes
    assert "oldR.dataset.mode !== ruleMode(card)" in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_edit_soft_wraps_a_hard_wrapped_spec_and_saves_untouched_lines_as_written():
    """↔ A spec hard-wrapped every ~90 chars could not use a stretched drawer in ✎ Edit (2026-10-04:
    a 1820-px drawer, text in the left 820 px). The editor now SHOWS hard-wrapped paragraphs / list
    items joined — only what the formatter already joins (so the formatted spec is identical) and
    never code (indented fences too), short lines, headings, tables, quotes — while each shown line
    keeps its source: an untouched editor saves nothing, and an edit re-writes only the edited line."""
    w = "words " * 12                                   # a 72-char run: a line long enough to be a wrap
    sample = (
        "# Title\n\n## Problem\n" + w + "\nhard wrapped by its author\n  " + w + "\n  and indented.\n\n"
        "1. First item " + w + "\n   continued here\n2. Second item\nNot a continuation: a new paragraph\n\n"
        "Short line one\nshort line two\n\n> a quote " + w + "\nafter the quote\n\n```\n" + w + "\ncode line two\n```\n"
        "- list item " + w + "\n    ```yaml\n    key: " + w + "\n      nested: true\n    ```\n"
        "| a | b |\n|---|---|\n| 1 | 2 |\n---\n- [ ] task " + w + "\n  more of the task\n"
    )
    script = r"""
      const fs = require("fs"); const src = fs.readFileSync(process.argv[1], "utf8");
      const grab = (n) => { const a = src.indexOf("function " + n + "("); return src.slice(a, src.indexOf("\n}\n", a) + 2); };
      const line = (n) => { const a = src.indexOf("var " + n); return src.slice(a, src.indexOf("\n", a) + 1); };
      (0, eval)(line("BLOCK_START") + line("WRAP_MIN") + ["softLines", "softEdit", "softShown", "softSource", "mdRender"].map(grab).join("\n"));
      const s = JSON.parse(process.argv[2]), L = softLines(s), shown = softShown(L), norm = (h) => h.replace(/\s+/g, " ");
      const sl = shown.split("\n"), k = sl.findIndex((x) => x.startsWith("1. First item")), ed = sl.slice();
      ed[k] = ed[k].replace("continued here", "continued HERE");
      const known = {}; L.forEach((x) => { if (x.v !== x.s) known[x.v] = x.s; });
      const E = softEdit(L, ed.join("\n"), known), saved = softSource(E);
      console.log(JSON.stringify({
        same: norm(mdRender(s).html) === norm(mdRender(shown).html),
        roundtrip: softSource(L) === s,
        untouched: softSource(softEdit(L, shown)) === s,
        before: s.split("\n").length, after: L.length,
        kept: ["Short line one\nshort line two", "    key: ", "\n      nested: true", "```\n" + "words ".repeat(12) + "\ncode line two"]
          .every((x) => shown.includes(x)),
        joined: shown.includes("words hard wrapped by its author") && shown.includes("words continued here"),
        local: saved === s.replace("words \n   continued here", "words continued HERE"),
        undo: softSource(softEdit(E, shown, known)) === s,     // Ctrl+Z back to what was shown = the stored spec
      }));
    """
    import json as _json
    out = subprocess.run(["node", "-e", script, str(_ROOT / "static" / "train" / "spec.js"), _json.dumps(sample)],
                         capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    r = _json.loads(out.stdout)
    assert r["same"] and r["roundtrip"] and r["untouched"] and r["after"] < r["before"], r
    assert r["kept"] and r["joined"] and r["local"] and r["undo"], r
    js = _train_js()
    drawer = js.split("function designDrawer(card) {", 1)[1].split("\n}\n", 1)[0]
    assert "ta.value = softShown(lines)" in drawer and "specInput(card, softSource(lines))" in drawer
    # a pasted hard-wrapped spec is shown joined too, remembered as pasted, and stays undoable
    paste = drawer.split('ta.addEventListener("paste"', 1)[1].split("\n    });\n", 1)[0]
    assert "learn(pl)" in paste and 'document.execCommand("insertText", false, softShown(pl))' in paste


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_train_js_still_parses():
    # the board's modules go in on stdin as --input-type=module: on Node 24 a plain `node --check
    # file.js` passes ANY file that has import/export, syntax error or not
    for path in _TRAIN_SOURCES:
        is_module = path.name == "train.js" or path.parent.name == "train"
        cmd = ["node", "--input-type=module", "--check"] if is_module else ["node", "--check", str(path)]
        out = subprocess.run(cmd, input=path.read_text(encoding="utf-8") if is_module else None,
                             capture_output=True, text=True, encoding="utf-8")
        assert out.returncode == 0, (path.name, out.stderr)

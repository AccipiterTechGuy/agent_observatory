"""Train role badges on the Terminal grid: bounded registry map, payload, and renderer."""
from __future__ import annotations

import asyncio
import ast
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from conveyor_engine import pane_info, runlock, runs


ROOT = Path(__file__).resolve().parent.parent
PANE_INFO_PY = ROOT / "conveyor_engine" / "pane_info.py"
OWNERSHIP_PY = ROOT / "loop_engine" / "ownership.py"
PTY_GRID_JS = (ROOT / "static" / "pty_grid.js").read_text(encoding="utf-8")
LIVE_PTY_HTML = (ROOT / "templates" / "live_pty.html").read_text(encoding="utf-8")

requires_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


@pytest.fixture(autouse=True)
def _isolated_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    pane_info.reset_cache()
    yield
    pane_info.reset_cache()


def _write_run(run_id: str, *, status: str = "running", panes=None, card="badge-card",
               shipped_at: str = "") -> None:
    path = runs.run_json_path(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "run_id": run_id,
        "card_slug": card,
        "status": status,
        "panes": panes if panes is not None else {},
        "shipped_at": shipped_at,
    }), encoding="utf-8")


def test_running_lock_holder_maps_all_registered_role_panes(monkeypatch):
    run_id = "2026-08-16_0100"
    _write_run(run_id, panes={"CO": "pane-co", "AU": "pane-au", "SU": "pane-su"},
               card="live-badge")
    monkeypatch.setattr(runlock, "live_locks", lambda: {1: {"pid": 123, "run_id": run_id}})

    got = pane_info.pane_train_info(now=1000.0, force=True)

    assert got == {
        "pane-co": {"run_id": run_id, "card_slug": "live-badge", "status": "running",
                    "role": "CO",
                    "pos": 1, "total": 3, "lane": 1},
        "pane-au": {"run_id": run_id, "card_slug": "live-badge", "status": "running",
                    "role": "AU",
                    "pos": 2, "total": 3, "lane": 1},
        "pane-su": {"run_id": run_id, "card_slug": "live-badge", "status": "running",
                    "role": "SU",
                    "pos": 3, "total": 3, "lane": 1},
    }


def test_subset_keeps_chart_positions_and_uses_coherent_chart_total():
    run_id = "2026-08-16_0101"
    _write_run(run_id, panes={"SU": "pane-su", "CO": "pane-co", "AU": ""})

    got = pane_info.pane_train_info(now=1000.0, force=True)

    assert got["pane-co"]["pos"] == 1
    assert got["pane-su"]["pos"] == 3
    assert got["pane-co"]["total"] == got["pane-su"]["total"] == 3


@pytest.mark.parametrize("status", ["blocked", "departing"])
def test_non_running_run_states_keep_registered_pane_badges(status):
    run_id = "2026-08-16_0102"
    _write_run(run_id, status=status, panes={"CO": "pane-co"})

    got = pane_info.pane_train_info(now=1000.0, force=True)["pane-co"]
    assert got["role"] == "CO"
    assert got["status"] == status


def test_shipped_run_still_badges_hours_later():
    run_id = "2026-08-16_0103"
    _write_run(run_id, status="shipped", panes={"CO": "pane-co"},
               shipped_at="2026-08-16T01:00:00+00:00")

    got = pane_info.pane_train_info(now=1_000_000.0, force=True)["pane-co"]
    assert got["role"] == "CO"
    assert got["status"] == "shipped"


def test_older_blocked_pane_survives_when_new_run_takes_lock(monkeypatch):
    older = "2026-08-16_0104"
    newer = "2026-08-16_0105"
    _write_run(older, status="blocked", panes={"CO": "older-pane"}, card="older-card")
    _write_run(newer, status="departing", panes={"CO": "newer-pane"}, card="newer-card")
    monkeypatch.setattr(runlock, "live_locks", lambda: {1: {"pid": 123, "run_id": newer}})

    got = pane_info.pane_train_info(now=1000.0, force=True)

    assert got["older-pane"]["run_id"] == older
    assert got["older-pane"]["status"] == "blocked"
    assert got["newer-pane"]["run_id"] == newer


@pytest.mark.parametrize(
    ("lock_id", "expected"),
    [
        ("2026-08-16_0002", ["2026-08-16_0002", "2026-08-16_0005", "2026-08-16_0006",
                             "2026-08-16_0007", "2026-08-16_0008", "2026-08-16_0009"]),
        ("2026-08-16_0009", ["2026-08-16_0005", "2026-08-16_0006", "2026-08-16_0007",
                             "2026-08-16_0008", "2026-08-16_0009"]),
    ],
)
def test_reads_exactly_lock_holder_plus_newest_five_deduped(monkeypatch, lock_id, expected):
    for n in range(10):
        _write_run(f"2026-08-16_{n:04d}", panes={"CO": f"pane-{n}"})
    monkeypatch.setattr(runlock, "live_locks", lambda: {1: {"pid": 123, "run_id": lock_id}})
    calls = []
    real_read = runs.read_run

    def counting_read(run_id):
        calls.append(run_id)
        return real_read(run_id)

    monkeypatch.setattr(runs, "read_run", counting_read)
    pane_info.pane_train_info(now=1000.0, force=True)

    assert calls == expected


def test_running_run_outranks_newer_non_running_collision():
    _write_run("2026-08-16_0106", status="running", panes={"CO": "same-pane"}, card="live")
    _write_run("2026-08-16_0107", status="blocked", panes={"AU": "same-pane"}, card="parked")

    got = pane_info.pane_train_info(now=1000.0, force=True)["same-pane"]

    assert got["run_id"] == "2026-08-16_0106"
    assert got["role"] == "CO"
    assert got["status"] == "running"


def test_missing_or_unreadable_registry_degrades_to_empty(monkeypatch):
    _write_run("2026-08-16_0108")
    runs.run_json_path("2026-08-16_0108").write_text("{not json", encoding="utf-8")
    assert pane_info.pane_train_info(now=1000.0, force=True) == {}

    monkeypatch.setattr(runs, "list_run_ids", lambda: (_ for _ in ()).throw(OSError("down")))
    assert pane_info.pane_train_info(now=1001.0, force=True) == {}


def test_train_display_map_is_eight_second_cached():
    run_id = "2026-08-16_0109"
    _write_run(run_id, panes={"CO": "pane-co"})
    first = pane_info.pane_train_info(now=1000.0)
    _write_run(run_id, panes={"CO": "pane-new"})

    assert pane_info.pane_train_info(now=1007.99) == first
    assert set(pane_info.pane_train_info(now=1008.01)) == {"pane-new"}


def test_cache_expires_when_clock_moves_backwards():
    run_id = "2026-08-16_0110"
    _write_run(run_id, panes={"CO": "stale-pane"})
    pane_info.pane_train_info(now=1000.0)
    _write_run(run_id, panes={"CO": "fresh-pane"})

    assert set(pane_info.pane_train_info(now=900.0)) == {"fresh-pane"}


def test_shipped_badge_does_not_restore_loop_ownership(monkeypatch):
    """The display rule must never become the loop engine's ownership source."""
    run_id = "2026-08-16_0111"
    _write_run(run_id, status="shipped", panes={"CO": "pane-co"})
    assert "pane-co" in pane_info.pane_train_info(now=1000.0, force=True)

    from loop_engine import ownership
    monkeypatch.setattr(ownership, "_crew_owned", lambda: {})
    ownership.reset_cache()
    assert ownership.owned_pane_ids(now=1000.0, force=True) == {}
    ownership.reset_cache()


def test_pane_map_imports_no_transcript_screen_or_recorder_and_ignores_source_setting(
        monkeypatch):
    tree = ast.parse(PANE_INFO_PY.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
    assert not any(any(word in name.lower() for word in (
        "transcript", "recorder", "screen", "colour", "color"
    )) for name in imported)

    _write_run("2026-08-16_0112", status="blocked", panes={"CO": "pane-co"})
    monkeypatch.delenv("OBSERVATORY_CHAT_HISTORY_ASSISTANT_SOURCES", raising=False)
    before = json.dumps(pane_info.pane_train_info(now=1000.0, force=True),
                        sort_keys=True, separators=(",", ":")).encode()
    monkeypatch.setenv("OBSERVATORY_CHAT_HISTORY_ASSISTANT_SOURCES", "pty")
    after = json.dumps(pane_info.pane_train_info(now=1001.0, force=True),
                       sort_keys=True, separators=(",", ":")).encode()
    assert before == after


def test_loop_ownership_module_is_byte_identical_and_keeps_running_only_semantics():
    from loop_engine import ownership

    assert hashlib.sha256(OWNERSHIP_PY.read_bytes()).hexdigest() == (
        "5661b90bb726ee18fe9f2470ad59feb2106748b49dc61de8269f959c6faeb4d9"
    )
    assert ownership.LIVE_TRAIN_STATUSES == frozenset({"running"})


def _install_terminal_fakes(monkeypatch, panes, *, train_map=None, crew_map=None,
                            train_error: Exception | None = None):
    from api import pane_live
    from conveyor_engine import pane_info as pane_info_mod
    from gallery_store import store as gallery_store
    from loop_engine import ownership
    from operator_settings import store as operator_store
    import crew

    monkeypatch.setattr(pane_live.holo_terminal, "list_panes_rich", lambda: list(panes))
    monkeypatch.setattr(pane_live.transcript_mod, "agent_process_for", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(pane_live._pane_state, "current_state", lambda *_a, **_k: {
        "state": "IDLE", "since_s": 1.0, "finished_s": None,
        "visual_state": "idle", "visual_reason": "settled_idle", "visual_since_s": 1.0,
    })
    monkeypatch.setattr(ownership, "owned_pane_ids", lambda *_a, **_k: {})
    monkeypatch.setattr(operator_store, "effective_gallery_settings",
                        lambda: {"terminal_bindings": {}})
    monkeypatch.setattr(gallery_store, "target_for_terminal",
                        lambda *_a, **_k: ("local", "test"))
    monkeypatch.setattr(gallery_store, "resolved_media", lambda *_a, **_k: {
        "set_id": None, "photo_url": None, "video_url": None,
    })

    class FakeCrewRegistry:
        def pane_crew_info(self):
            return dict(crew_map or {})

    monkeypatch.setattr(crew, "get_registry", lambda: FakeCrewRegistry())
    if train_error is None:
        monkeypatch.setattr(pane_info_mod, "pane_train_info", lambda: dict(train_map or {}))
    else:
        def _raise():
            raise train_error
        monkeypatch.setattr(pane_info_mod, "pane_train_info", _raise)
    return pane_live


def _terminal_rows(pane_live):
    response = asyncio.run(pane_live.api_terminals())
    return json.loads(response.body)["terminals"]


def _pane(pane_id: str) -> dict:
    return {"pane_id": pane_id, "addr": pane_id, "command": "bash", "agent_kind": "shell",
            "title": pane_id, "active": False, "alive": True, "dead": False, "cwd": "/tmp"}


def test_terminals_rows_carry_train_fields_and_none_for_plain_and_crew(monkeypatch):
    panes = [_pane("train-pane"), _pane("crew-pane"), _pane("plain-pane")]
    pane_live = _install_terminal_fakes(
        monkeypatch, panes,
        train_map={"train-pane": {"run_id": "2026-08-16_0106", "card_slug": "card-x",
                                   "status": "blocked", "role": "CO", "pos": 1, "total": 3}},
        crew_map={"crew-pane": {"crew_id": "crew-x", "role_token": "coder",
                                 "pos": 2, "total": 4}},
    )
    rows = {row["pane_id"]: row for row in _terminal_rows(pane_live)}

    assert {key: rows["train-pane"][key] for key in (
        "train_role", "train_pos", "train_total", "train_run_id", "train_card", "train_status"
    )} == {"train_role": "CO", "train_pos": 1, "train_total": 3,
           "train_run_id": "2026-08-16_0106", "train_card": "card-x",
           "train_status": "blocked"}
    assert rows["train-pane"]["train_owner"] == "Train 1"     # 🛤 no lane in the map = lane 1
    for pane_id in ("crew-pane", "plain-pane"):
        assert all(rows[pane_id][key] is None for key in (
            "train_owner", "train_role", "train_pos", "train_total", "train_run_id",
            "train_card", "train_status"
        ))
    assert rows["crew-pane"]["crew_role"] == "coder"


def test_terminals_still_builds_when_train_registry_raises(monkeypatch):
    pane_live = _install_terminal_fakes(
        monkeypatch, [_pane("plain-pane")], train_error=OSError("registry unreadable"))
    rows = _terminal_rows(pane_live)
    assert len(rows) == 1 and rows[0]["pane_id"] == "plain-pane"
    assert rows[0]["train_role"] is None


def test_zero_panes_never_consults_any_badge_or_ownership_map(monkeypatch):
    from api import pane_live
    from conveyor_engine import pane_info as pane_info_mod
    from loop_engine import ownership
    import crew

    monkeypatch.setattr(pane_live.holo_terminal, "list_panes_rich", lambda: [])
    calls = {"train": 0, "crew": 0, "ownership": 0}

    def _count(name):
        def inner(*_a, **_k):
            calls[name] += 1
            raise AssertionError(f"{name} map consulted with no panes")
        return inner

    class FakeCrewRegistry:
        pane_crew_info = _count("crew")

    monkeypatch.setattr(crew, "get_registry", lambda: FakeCrewRegistry())
    monkeypatch.setattr(pane_info_mod, "pane_train_info", _count("train"))
    monkeypatch.setattr(ownership, "owned_pane_ids", _count("ownership"))

    assert _terminal_rows(pane_live) == []
    assert calls == {"train": 0, "crew": 0, "ownership": 0}


def _js_function(name: str) -> str:
    start = PTY_GRID_JS.index(f"function {name}(")
    brace = PTY_GRID_JS.index("{", start)
    depth = 0
    for pos in range(brace, len(PTY_GRID_JS)):
        if PTY_GRID_JS[pos] == "{":
            depth += 1
        elif PTY_GRID_JS[pos] == "}":
            depth -= 1
            if depth == 0:
                return PTY_GRID_JS[start:pos + 1]
    raise AssertionError(f"unterminated JS function {name}")


def test_train_span_exists_is_empty_hidden_and_uses_its_own_tint():
    assert '<span class="train"></span>' in PTY_GRID_JS
    assert ".tile .hd .train:empty { display:none; }" in LIVE_PTY_HTML
    assert "--train-holo:#5fd0ff" in LIVE_PTY_HTML
    train_rule = LIVE_PTY_HTML[LIVE_PTY_HTML.index(".tile .hd .train {"):
                               LIVE_PTY_HTML.index(".tile .hd .train:empty")]
    assert "var(--train-holo)" in train_rule
    assert "var(--green" not in train_rule
    assert "setCrew(t.el, s);" in PTY_GRID_JS and "setTrain(t.el, s);" in PTY_GRID_JS


@requires_node
def test_badge_renderer_prints_exact_train_text_and_is_owner_agnostic():
    source = _js_function("setTrain")
    assert '"Train"' not in source and "'Train'" not in source
    harness = source + r'''
const badge = {textContent: "", title: ""};
const el = {querySelector: (selector) => selector === ".train" ? badge : null};
setTrain(el, {train_owner: "Train", train_role: "CO", train_pos: 1, train_total: 3,
              train_status: "blocked", train_run_id: "2026-08-16_0107",
              train_card: "badge-card"});
const train = {text: badge.textContent, title: badge.title};
setTrain(el, {train_owner: "Foundry", train_role: "AR", train_pos: 1, train_total: 10,
              train_run_id: "foundry-run", train_card: "game-card"});
const foundry = {text: badge.textContent, title: badge.title};
setTrain(el, {train_owner: null, train_role: null});
const empty = {text: badge.textContent, title: badge.title};
process.stdout.write(JSON.stringify({train, foundry, empty}));
'''
    out = subprocess.run(["node", "-e", harness], capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got["train"] == {
        "text": "Train CO",
        "title": "train role CO — 1 of 3 · blocked\n2026-08-16_0107\nbadge-card",
    }
    assert got["foundry"]["text"] == "Foundry AR"
    assert got["empty"] == {"text": "", "title": ""}


def test_a_second_coder_pane_is_badged_co2_on_the_coder_step():
    """After a coder switch the run records a ``CO2`` pane: it badges as "Train <lane> CO2" and
    sits on the CO step of the three-seat chart (position 1 of 3), beside coder 1's pane."""
    run_id = "2026-08-16_0102"
    _write_run(run_id, panes={"CO": "pane-co", "AU": "pane-au", "SU": "pane-su",
                              "CO2": "pane-co2"})
    got = pane_info.pane_train_info(now=1000.0, force=True)
    assert got["pane-co2"]["role"] == "CO2"
    assert (got["pane-co2"]["pos"], got["pane-co2"]["total"]) == (1, 3)
    assert got["pane-co"]["role"] == "CO" and got["pane-au"]["pos"] == 2

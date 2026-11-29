from __future__ import annotations

import asyncio
import importlib
import threading

import httpx
import pytest

from operator_settings import store as op_store


@pytest.fixture()
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "operator_settings.yaml"
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    return path


def _appmod():
    return importlib.import_module("app")


def _request(method: str, path: str, **kwargs):
    async def go():
        transport = httpx.ASGITransport(app=_appmod().app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(go())


def _mock_live_panes(monkeypatch, rows=None, visual_states=None):
    appmod = _appmod()
    rows = rows or [
        {"addr": "p1", "pane_id": "p1", "dead": False, "command": "codex",
         "agent_kind": "codex", "title": "codex", "active": False},
    ]
    visual_states = visual_states or {}

    class FakePaneState:
        def visual_state(self, pane_id):
            return visual_states.get(pane_id, "idle")

        def current_state(self, _pane_id, _now=None):
            return {
                "state": "IDLE",
                "since_s": 0,
                "finished_s": None,
                "visual_state": "idle",
                "visual_reason": "test",
                "visual_since_s": 0,
            }

    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", lambda: list(rows))
    # A4: gather_panes() (which the /api/loop_engine routes call) moved to runtime.loops and
    # reads ITS _pane_state; the pane-detail routes still read app's. Patch both with the SAME
    # fake so neither side falls back to the real PaneState.
    from runtime import loops as loopsmod
    fake_pane_state = FakePaneState()
    monkeypatch.setattr(appmod, "_pane_state", fake_pane_state)
    monkeypatch.setattr(loopsmod, "_pane_state", fake_pane_state)
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda _pid: (None, None))

    from gallery_store import store as gstore
    monkeypatch.setattr(gstore, "target_for_terminal", lambda *_args, **_kwargs: ("local", "test"))
    monkeypatch.setattr(
        gstore,
        "resolved_media",
        lambda _target, _state: {"set_id": "robot", "photo_url": None},
    )
    return appmod


def test_loop_engine_get_defaults_off_and_settings_snapshot(settings_file, monkeypatch):
    _mock_live_panes(monkeypatch)

    r = _request("GET", "/api/loop_engine")
    assert r.status_code == 200
    data = r.json()
    assert data["enabled"] is False
    assert data["auto_enroll"] is False
    assert data["continue_word"] == "continue"
    assert "continue" in data["allowed_words"]
    assert data["enrolled"] == []
    assert data["excluded"] == []
    assert data["revision"] == 0
    assert data["watched"] == []

    r = _request("GET", "/api/settings")
    assert r.status_code == 200
    block = r.json()["settings"]["loop_engine"]
    assert block["enabled"] is False
    assert block["revision"] == 0


def test_loop_engine_pane_toggle_updates_lists_in_both_modes(settings_file, monkeypatch):
    _mock_live_panes(monkeypatch)

    r = _request("POST", "/api/loop_engine/pane/p1", json={"keep_alive": True, "revision": 0})
    assert r.status_code == 200
    assert r.json() == {"revision": 1, "keep_alive": True}
    block = op_store.effective_loop_engine()
    assert block["enrolled_panes"] == ["p1"]
    assert block["excluded_panes"] == []

    op_store.save_loop_engine({**block, "enabled": True, "auto_enroll": True}, expected_revision=1)

    r = _request("POST", "/api/loop_engine/pane/p1", json={"keep_alive": False, "revision": 2})
    assert r.status_code == 200
    assert r.json() == {"revision": 3, "keep_alive": False}
    block = op_store.effective_loop_engine()
    assert block["excluded_panes"] == ["p1"]

    r = _request("POST", "/api/loop_engine/pane/p1", json={"keep_alive": True, "revision": 3})
    assert r.status_code == 200
    assert r.json() == {"revision": 4, "keep_alive": True}
    assert op_store.effective_loop_engine()["excluded_panes"] == []


def test_loop_engine_watched_uses_enrollment_not_visual_state(settings_file, monkeypatch):
    _mock_live_panes(monkeypatch, visual_states={"p1": "waiting"})
    op_store.save_loop_engine({"enabled": True, "auto_enroll": True}, expected_revision=0)

    r = _request("GET", "/api/loop_engine")
    assert r.status_code == 200
    assert r.json()["watched"] == ["p1"]


def test_loop_engine_same_revision_concurrent_toggles_conflict(settings_file, monkeypatch):
    _mock_live_panes(monkeypatch, rows=[
        {"addr": "p1", "pane_id": "p1", "dead": False, "command": "codex", "agent_kind": "codex"},
        {"addr": "p2", "pane_id": "p2", "dead": False, "command": "claude", "agent_kind": "claude"},
    ])
    barrier = threading.Barrier(2)
    statuses = []

    def worker(pane_id):
        barrier.wait(timeout=2)
        r = _request("POST", f"/api/loop_engine/pane/{pane_id}",
                     json={"keep_alive": True, "revision": 0})
        statuses.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(pane_id,)) for pane_id in ("p1", "p2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert sorted(statuses) == [200, 409]
    block = op_store.effective_loop_engine()
    assert block["revision"] == 1
    assert len(block["enrolled_panes"]) == 1


def test_settings_loop_engine_uses_cas_and_cannot_clobber_toggle(settings_file, monkeypatch):
    _mock_live_panes(monkeypatch)

    r = _request("POST", "/api/settings", json={
        "loop_engine": {
            "revision": 0,
            "enabled": True,
            "auto_enroll": True,
            "allowed_words": ["continue", "resume"],
            "continue_word": "resume",
        },
    })
    assert r.status_code == 200
    block = r.json()["settings"]["loop_engine"]
    assert block["revision"] == 1
    assert block["enabled"] is True
    assert block["continue_word"] == "resume"

    r = _request("POST", "/api/loop_engine/pane/p1", json={"keep_alive": False, "revision": 1})
    assert r.status_code == 200
    assert op_store.effective_loop_engine()["excluded_panes"] == ["p1"]

    r = _request("POST", "/api/settings", json={
        "crew": {"all_aboard_timeout_seconds": 7200},
    })
    assert r.status_code == 200
    assert op_store.effective_loop_engine()["excluded_panes"] == ["p1"]

    r = _request("POST", "/api/settings", json={
        "loop_engine": {
            "revision": 1,
            "enabled": False,
            "auto_enroll": False,
            "excluded_panes": [],
        },
    })
    assert r.status_code == 409
    block = op_store.effective_loop_engine()
    assert block["revision"] == 2
    assert block["excluded_panes"] == ["p1"]


def test_api_terminals_carries_loop_engine_fields(settings_file, monkeypatch):
    _mock_live_panes(monkeypatch)
    op_store.save_loop_engine({
        "enabled": True,
        "auto_enroll": False,
        "enrolled_panes": ["p1"],
    }, expected_revision=0)

    r = _request("GET", "/api/terminals")
    assert r.status_code == 200
    data = r.json()
    assert data["loop_engine_enabled"] is True
    row = data["terminals"][0]
    assert row["pane_id"] == "p1"
    assert row["keep_alive"] is True
    assert {"addr", "pane_id", "command", "title", "active", "state", "since_s"} <= set(row)


# ---------------------------------------------------------------------------
# The Settings RULES EDITOR (2026-07-17 operator ask): the Settings section shows the DEFINED rules
# read from the three human-editable rule files, and an operator edit is validated, persisted back to
# those files, revision-bumped, and HOT-RELOADED into the running supervisor without a restart.
# ---------------------------------------------------------------------------
@pytest.fixture()
def rules_sandbox(tmp_path, monkeypatch):
    """A private COPY of the real rule files, so an editor test never mutates the shipped rules."""
    import shutil
    from loop_engine import patterns, rules_editor
    src = patterns.RULES_DIR
    dst = tmp_path / "rules"
    shutil.copytree(src, dst)
    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(patterns, "RULES_DIR", dst)
    monkeypatch.setattr(rules_editor, "RULES_DIR", dst)
    return dst


def test_rules_get_lists_defined_rules_from_the_rule_files(settings_file, rules_sandbox):
    r = _request("GET", "/api/loop_engine/rules")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] > 0
    buckets = {b["key"]: b for b in data["buckets"]}
    assert set(buckets) == {"always_blocking", "limits", "errors"}
    assert buckets["errors"]["file"] == "CLI_ERROR_PATTERNS.md"
    by_name = {r_["name"]: r_ for b in data["buckets"] for r_ in b["rules"]}
    rule = by_name["rate_limit_or_quota_pressure"]
    # name, category, match patterns, action/schedule, enabled — the fields the section renders
    assert rule["category"] == "transient_error"
    assert rule["action"] == "retry_with_backoff"
    assert rule["retry_schedule"][:1] == ["30s"]
    assert rule["enabled"] is True and rule["sends"] is True
    assert any("capacity" in p for p in rule["match"])


def test_rules_edit_persists_to_the_rule_file_and_bumps_revision(settings_file, rules_sandbox):
    before = _request("GET", "/api/loop_engine/rules").json()["revision"]
    r = _request("POST", "/api/loop_engine/rules", json={
        "op": "add_pattern", "bucket": "errors", "rule": "rate_limit_or_quota_pressure",
        "pattern": r"^\s*⚠\s*Provider is throttling\b"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["revision"] == before + 1
    # the FILE is the source of truth — the pattern must be in it
    text = (rules_sandbox / "CLI_ERROR_PATTERNS.md").read_text(encoding="utf-8")
    assert "Provider is throttling" in text
    listed = _request("GET", "/api/loop_engine/rules").json()
    by_name = {r_["name"]: r_ for b in listed["buckets"] for r_ in b["rules"]}
    assert any("Provider is throttling" in p
               for p in by_name["rate_limit_or_quota_pressure"]["match"])


def test_rules_edit_preserves_the_files_comments(settings_file, rules_sandbox):
    """The comments record WHY each pattern has its shape — an edit must not strip them."""
    path = rules_sandbox / "CLI_ERROR_PATTERNS.md"
    before = path.read_text(encoding="utf-8")
    _request("POST", "/api/loop_engine/rules", json={
        "op": "set_enabled", "bucket": "errors", "rule": "tool_or_mcp_failure", "enabled": False})
    after = path.read_text(encoding="utf-8")
    count = lambda t: sum(1 for l in t.splitlines() if l.strip().startswith("#"))
    assert count(after) == count(before) > 0
    assert "2026-07-17 INCIDENT RULE" in after


@pytest.mark.parametrize("payload, why", [
    ({"op": "add_pattern", "bucket": "errors", "rule": "rate_limit_or_quota_pressure",
      "pattern": "[unclosed"}, "invalid regex"),
    ({"op": "add_pattern", "bucket": "errors", "rule": "rate_limit_or_quota_pressure",
      "pattern": "   "}, "empty pattern"),
    ({"op": "set_enabled", "bucket": "errors", "rule": "no_such_rule", "enabled": False},
     "unknown rule"),
    ({"op": "remove_pattern", "bucket": "errors", "rule": "rate_limit_or_quota_pressure",
      "index": 99}, "index out of range"),
    ({"op": "set_enabled", "bucket": "nope", "rule": "tool_or_mcp_failure", "enabled": False},
     "unknown bucket"),
    ({"op": "wat", "bucket": "errors", "rule": "tool_or_mcp_failure"}, "unknown op"),
])
def test_rules_edit_rejects_invalid_input(settings_file, rules_sandbox, payload, why):
    path = rules_sandbox / "CLI_ERROR_PATTERNS.md"
    before = path.read_text(encoding="utf-8")
    r = _request("POST", "/api/loop_engine/rules", json=payload)
    assert r.status_code == 400, why
    assert path.read_text(encoding="utf-8") == before, "a rejected edit must not touch the file"


def test_rule_edited_via_the_api_is_live_on_the_next_tick_without_a_restart(settings_file,
                                                                           rules_sandbox):
    """Verification (e) — the supervisor's ruleset hot-reloads; it used to be loaded once at start."""
    from loop_engine import matcher, runner

    holder = runner.RulesetHolder()
    first = holder.current()
    assert first.by_name("tool_or_mcp_failure").enabled is True
    assert holder.current() is first, "an unchanged ruleset is not needlessly rebuilt"

    r = _request("POST", "/api/loop_engine/rules", json={
        "op": "set_enabled", "bucket": "errors", "rule": "tool_or_mcp_failure", "enabled": False})
    assert r.status_code == 200

    reloaded = holder.current()                      # the very next tick — no restart in between
    assert reloaded is not first
    assert reloaded.by_name("tool_or_mcp_failure").enabled is False
    # and the disabled rule genuinely stops matching
    assert matcher.first_text_match_ev(reloaded.errors, "⚠ tool call failed: bad args") is None


# ---------------------------------------------------------------------------
# OWNERSHIP GUARD, end to end through the visible API surface (rework #1, 2026-07-18).
#
# The guard shipped in enrollment.watched_panes but two call sites had not been brought along, so
# the three surfaces disagreed with each other:
#   * /api/terminals asked is_keep_alive WITHOUT the pane snapshot, so it could not run the guard and
#     advertised keep_alive=true for a pane that /api/loop_engine's `watched` correctly excluded;
#   * the per-pane toggle, under auto_enroll, only ever edited excluded_panes — which does nothing
#     for an owned pane — so the "explicit enrolment overrides ownership" promise in the enrollment
#     docstring was not actually reachable from the UI.
# These tests pin all three surfaces AGREEING, for an owned pane and for an ordinary one.
# ---------------------------------------------------------------------------
CREW_WORKTREE_CWD = "/home/user/agent_observatory_v1/.crew-worktrees/2026-07-17_0002"


@pytest.fixture(autouse=True)
def _no_real_run_registries(tmp_path, monkeypatch):
    """These tests must never consult the REAL crew manifest / train_runs.

    /api/terminals and gather_panes now resolve registry ownership, so without this an unrelated
    live run on the developer's box could change what these tests see.
    """
    from loop_engine import ownership
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "no_train_runs"))
    monkeypatch.setattr(ownership, "_crew_owned", lambda: {})
    ownership.reset_cache()
    yield
    ownership.reset_cache()


def _own_panes(monkeypatch, mapping):
    """Declare which pane ids a LIVE run owns, as the registry resolver would report them."""
    from loop_engine import ownership
    monkeypatch.setattr(ownership, "owned_pane_ids",
                        lambda **_kw: dict(mapping))


def _pane_row(pane_id: str, cwd: str = ""):
    return {"addr": pane_id, "pane_id": pane_id, "dead": False, "command": "claude",
            "agent_kind": "claude", "title": "claude", "active": False, "cwd": cwd}


def _arm_auto_enroll(settings_file):
    rev = _request("GET", "/api/loop_engine").json()["revision"]
    r = _request("POST", "/api/settings", json={
        "loop_engine": {"enabled": True, "auto_enroll": True, "dry_run": True, "revision": rev}})
    assert r.status_code == 200


def _surfaces():
    """(watched, enrolled, excluded, keep_alive-per-terminal-row, revision) — the three surfaces."""
    le = _request("GET", "/api/loop_engine").json()
    terminals = _request("GET", "/api/terminals").json().get("terminals", [])
    return (le["watched"], le["enrolled"], le["excluded"],
            [t.get("keep_alive") for t in terminals], le["revision"])


def test_owned_pane_keep_alive_flag_agrees_with_watched(settings_file, monkeypatch):
    """/api/terminals must not advertise a ✓ that the engine does not honour."""
    _mock_live_panes(monkeypatch, rows=[_pane_row("owned1", CREW_WORKTREE_CWD)])
    _arm_auto_enroll(settings_file)
    watched, enrolled, excluded, keep_alive, _rev = _surfaces()
    assert watched == [], "a crew-owned pane is not auto-enrolled"
    assert keep_alive == [False], "the ✓ must agree with `watched` (it used to report True)"
    assert enrolled == [] and excluded == []


def test_explicit_enrolment_of_an_owned_pane_is_reachable_through_the_toggle(settings_file,
                                                                            monkeypatch):
    """Ticking ✓ on an owned pane must PERSIST an explicit override, and untick must remove it."""
    _mock_live_panes(monkeypatch, rows=[_pane_row("owned1", CREW_WORKTREE_CWD)])
    _arm_auto_enroll(settings_file)
    _watched, _enr, _exc, _ka, rev = _surfaces()

    r = _request("POST", "/api/loop_engine/pane/owned1", json={"keep_alive": True, "revision": rev})
    assert r.status_code == 200 and r.json()["keep_alive"] is True
    watched, enrolled, excluded, keep_alive, rev = _surfaces()
    assert enrolled == ["owned1"], "an owned pane can only be enrolled explicitly"
    assert watched == ["owned1"] and keep_alive == [True], "all three surfaces must agree"

    r = _request("POST", "/api/loop_engine/pane/owned1", json={"keep_alive": False, "revision": rev})
    assert r.status_code == 200
    watched, enrolled, excluded, keep_alive, _rev = _surfaces()
    assert enrolled == [], "unticking drops the override..."
    assert watched == [] and keep_alive == [False], "...and ownership excludes it again"


def test_unowned_pane_toggle_still_uses_excluded_panes(settings_file, monkeypatch):
    """Regression: the ordinary auto-enroll path is unchanged by the ownership branch."""
    _mock_live_panes(monkeypatch, rows=[_pane_row("plain1", "/home/user/agent_observatory_v1")])
    _arm_auto_enroll(settings_file)
    watched, enrolled, excluded, keep_alive, rev = _surfaces()
    assert watched == ["plain1"] and keep_alive == [True] and excluded == []

    r = _request("POST", "/api/loop_engine/pane/plain1", json={"keep_alive": False, "revision": rev})
    assert r.status_code == 200
    watched, enrolled, excluded, keep_alive, rev = _surfaces()
    assert excluded == ["plain1"] and enrolled == [], "unowned panes still opt out via excluded_panes"
    assert watched == [] and keep_alive == [False]

    r = _request("POST", "/api/loop_engine/pane/plain1", json={"keep_alive": True, "revision": rev})
    assert r.status_code == 200
    watched, enrolled, excluded, keep_alive, _rev = _surfaces()
    assert excluded == [] and watched == ["plain1"] and keep_alive == [True]


def test_untick_in_auto_mode_drops_a_leftover_explicit_enrolment(settings_file, monkeypatch):
    """LIVEAPI-03: a pane ticked while auto-enroll was OFF lands in enrolled_panes; after the
    switch to auto mode an untick must still stop it — is_keep_alive() reads enrolled_panes
    first, so only adding it to excluded_panes left it watched while the route said False."""
    _mock_live_panes(monkeypatch, rows=[_pane_row("plain1", "/home/user/agent_observatory_v1")])
    rev = _request("GET", "/api/loop_engine").json()["revision"]
    assert _request("POST", "/api/settings", json={"loop_engine": {
        "enabled": True, "auto_enroll": False, "dry_run": True, "revision": rev}}).status_code == 200
    rev = _request("GET", "/api/loop_engine").json()["revision"]
    r = _request("POST", "/api/loop_engine/pane/plain1", json={"keep_alive": True, "revision": rev})
    assert r.status_code == 200
    # switch auto-enroll on the way static/settings.js does: the whole block, enrolled_panes included
    rev = _request("GET", "/api/loop_engine").json()["revision"]
    assert _request("POST", "/api/settings", json={"loop_engine": {
        "enabled": True, "auto_enroll": True, "dry_run": True,
        "enrolled_panes": ["plain1"], "revision": rev}}).status_code == 200
    watched, enrolled, excluded, keep_alive, rev = _surfaces()
    assert enrolled == ["plain1"] and watched == ["plain1"]

    r = _request("POST", "/api/loop_engine/pane/plain1", json={"keep_alive": False, "revision": rev})
    assert r.status_code == 200 and r.json()["keep_alive"] is False
    watched, enrolled, excluded, keep_alive, _rev = _surfaces()
    assert watched == [] and keep_alive == [False], "the untick must actually stop keep-alive"
    assert enrolled == [] and excluded == ["plain1"]


def test_owned_and_unowned_panes_side_by_side(settings_file, monkeypatch):
    """The guard is per-pane: an owned pane is skipped while its neighbour is auto-enrolled."""
    _mock_live_panes(monkeypatch, rows=[_pane_row("owned1", CREW_WORKTREE_CWD),
                                        _pane_row("train1", "/home/x/.train-worktrees/2026-07-18_0017"),
                                        _pane_row("plain1", "/home/user/agent_observatory_v1")])
    _arm_auto_enroll(settings_file)
    watched, _enr, _exc, keep_alive, _rev = _surfaces()
    assert watched == ["plain1"]
    assert keep_alive == [False, False, True], "crew- and train-owned panes both skipped"


def test_terminals_row_names_the_owning_engine(settings_file, monkeypatch):
    """The ✓ tag has to EXPLAIN itself (card req 8: an override must be visible).

    `keep_alive_owner` is what lets the Live page say "skipped: a running crew drives this pane —
    click to override" instead of showing an unexplained un-ticked tag.
    """
    _mock_live_panes(monkeypatch, rows=[_pane_row("owned1", CREW_WORKTREE_CWD),
                                        _pane_row("plain1", "/home/user/agent_observatory_v1")])
    _arm_auto_enroll(settings_file)
    rows = {t["pane_id"]: t for t in _request("GET", "/api/terminals").json()["terminals"]}
    assert rows["owned1"]["keep_alive_owner"] == "crew"
    assert rows["plain1"]["keep_alive_owner"] == ""


def test_registered_role_pane_outside_a_worktree_is_not_auto_enrolled(settings_file, monkeypatch):
    """REWORK #2 — the registry is the authoritative ownership signal; cwd alone misses this pane.

    A crew/train role pane can legitimately run in a sandbox/arena/local workspace. Before this, such
    a pane was auto-enrolled and nudgeable even while its own engine was driving it.
    """
    _mock_live_panes(monkeypatch, rows=[_pane_row("role1", "/tmp/arena-role1"),
                                        _pane_row("plain1", "/home/user/agent_observatory_v1")])
    _own_panes(monkeypatch, {"role1": "train"})
    _arm_auto_enroll(settings_file)
    watched, enrolled, excluded, keep_alive, rev = _surfaces()
    assert watched == ["plain1"], "a registered role pane is not auto-enrolled"
    assert keep_alive == [False, True], "the ✓ agrees with watched on all surfaces"
    rows = {t["pane_id"]: t for t in _request("GET", "/api/terminals").json()["terminals"]}
    assert rows["role1"]["keep_alive_owner"] == "train", "the tag must name the owning engine"

    # ...and the explicit override still reaches it, visibly (card req 8)
    r = _request("POST", "/api/loop_engine/pane/role1", json={"keep_alive": True, "revision": rev})
    assert r.status_code == 200
    watched, enrolled, _exc, keep_alive, _rev = _surfaces()
    assert enrolled == ["role1"] and sorted(watched) == ["plain1", "role1"]
    assert keep_alive == [True, True]


# -- per-CLI send behaviour (Settings → Keep-alive) ------------------------------------------------
def test_cli_behaviour_covers_every_wired_cli(settings_file, monkeypatch):
    """The readout must list the spawn-button CLIs, not a hand-kept subset that silently goes stale."""
    _mock_live_panes(monkeypatch)
    from observatory import config

    shells = set(getattr(config, "_SHELL_ARGV", {}) or {})
    expected = [k for k in config.AGENT_ARGV if k not in shells]

    rows = _request("GET", "/api/loop_engine").json()["cli_behaviour"]
    assert [r["cli"] for r in rows] == expected
    assert all(r["sends"] for r in rows), "every CLI gets the continue word — that is the base action"


def test_cli_behaviour_reports_the_real_quirks_not_a_restatement(settings_file, monkeypatch):
    """claude and kimi press a key, agy only reads past its prompt, everyone else is plain."""
    _mock_live_panes(monkeypatch)
    rows = {r["cli"]: r for r in _request("GET", "/api/loop_engine").json()["cli_behaviour"]}

    assert rows["claude"]["dismiss_key"] == "enter"
    assert rows["claude"]["arms_through_prompt"] is True

    # kimi's cache-expired panel is answered with "Compact and continue" (2026-08-10)
    assert rows["kimi"]["dismiss_key"] == "enter"
    assert rows["kimi"]["arms_through_prompt"] is True
    assert "Compact and continue" in rows["kimi"]["note"]

    assert rows["antigravity"]["dismiss_key"] is None      # read past the survey, never type into it
    assert rows["antigravity"]["arms_through_prompt"] is True

    for cli in ("codex", "opencode", "qwen", "hermes", "grok"):
        assert rows[cli]["dismiss_key"] is None, cli
        assert rows[cli]["arms_through_prompt"] is False, cli


def test_cli_behaviour_tracks_the_quirk_module_not_a_copy(settings_file, monkeypatch):
    """The table is DERIVED: retire the Claude panel quirk and the row must stop advertising a key.

    This is the whole point of building it from cli_quirks' own predicates — a hardcoded HTML/JSON
    list would keep telling the operator the engine presses Enter long after it stopped.
    """
    _mock_live_panes(monkeypatch)
    from loop_engine import cli_quirks

    monkeypatch.setattr(cli_quirks, "claude_limit_panel", lambda screen: False)
    rows = {r["cli"]: r for r in _request("GET", "/api/loop_engine").json()["cli_behaviour"]}
    assert rows["claude"]["dismiss_key"] is None
    assert rows["claude"]["arms_through_prompt"] is False

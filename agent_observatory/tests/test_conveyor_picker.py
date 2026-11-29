"""conveyor_engine T2a — the picker, the transitions, and the repo probe (PURE LOGIC).

Everything here is exercised over a THROWAWAY ``OBSERVATORY_TRAIN_DIR`` store (the same
env door ``test_train_store.py`` uses) with ``HOME`` pointed at a tmp home so a card's
``~/…`` repo_path resolves to real tmp dirs — no real board file, no real repo, and no
pane/ptyd/spawn anywhere (this bite is zero-panes by contract).

Board states are built by writing card JSON straight into the store's cards dir (the
migration-test trick), so the picker can be fed arbitrary column layouts without walking
each card through the seal-gate UI flow. The picker then reads them back — normalized —
via ``train_store.list_cards()``.
"""
from __future__ import annotations

import importlib
import json

import pytest

import train_store as ts
from conveyor_engine import picker, repo_probe, transitions


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Throwaway train dir + tmp HOME (so ``~/…`` repo paths resolve to tmp dirs)."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    importlib.reload(ts)                      # re-read env (harmless + future-proof)
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    yield ts


def _write_card(store, slug, *, status="on_rails", track=None, sealed=True,
                repo_path="", order=0.0, title=None, verdict=""):
    """Persist a card JSON directly (bypasses the seal-gate flow) for board setup."""
    store._cards_dir().mkdir(parents=True, exist_ok=True)
    card = {
        "slug": slug,
        "title": title or slug,
        "status": status,
        "sealed": sealed,
        "track": track,
        "repo_path": repo_path,
        "order": order,
        "verdict": verdict,
        "created_at": "2026-07-05T00:00:00+03:00",
    }
    store._card_file(slug).write_text(json.dumps(card), encoding="utf-8")


def _ready_repo(tmp_path, name):
    """Make a real dir under the tmp HOME and return the ``~/…`` form to seal onto a card."""
    d = tmp_path / "home" / name
    d.mkdir(parents=True, exist_ok=True)
    return f"~/{name}"


# ============================================================== picker: pick_next
def test_empty_board_no_pick(store):
    assert picker.pick_next(store.list_cards()) == (None, [])


def test_top_down_pick_first_ready(store, tmp_path):
    _write_card(store, "first", order=0.0, repo_path=_ready_repo(tmp_path, "first"))
    _write_card(store, "second", order=1.0, repo_path=_ready_repo(tmp_path, "second"))
    card, skipped = picker.pick_next(store.list_cards())
    assert card["slug"] == "first"          # lowest order departs first
    assert skipped == []


def test_board_order_within_a_track_respected(store, tmp_path):
    # Same track, both ready, no freeze: the top (order 0) departs.
    _write_card(store, "lane-b", track=2, order=1.0, repo_path=_ready_repo(tmp_path, "b"))
    _write_card(store, "lane-a", track=2, order=0.0, repo_path=_ready_repo(tmp_path, "a"))
    card, skipped = picker.pick_next(store.list_cards())
    assert card["slug"] == "lane-a" and skipped == []


def test_any_in_progress_blocks_all_departures(store, tmp_path):
    _write_card(store, "running", status="in_progress", repo_path=_ready_repo(tmp_path, "r"))
    _write_card(store, "waiting", status="on_rails", order=0.0,
                repo_path=_ready_repo(tmp_path, "w"))
    # One departure at a time, board-wide — nothing departs, no loud skips reported.
    assert picker.pick_next(store.list_cards()) == (None, [])


def test_track_freeze_skips_only_that_track(store, tmp_path):
    # A BLOCKED card on track 2 freezes ONLY track 2; track 3 feeds forward normally.
    _write_card(store, "blocked-2", status="blocked", track=2)
    _write_card(store, "rails-2", status="on_rails", track=2, order=0.0,
                repo_path=_ready_repo(tmp_path, "t2"))
    _write_card(store, "rails-3", status="on_rails", track=3, order=1.0,
                repo_path=_ready_repo(tmp_path, "t3"))
    card, skipped = picker.pick_next(store.list_cards())
    assert card["slug"] == "rails-3"        # track 2 skipped (silently), track 3 departs
    assert skipped == []                    # a track-freeze is NOT a loud skip


def test_in_progress_track_also_freezes_its_lane(store, tmp_path):
    # The freeze set includes IN PROGRESS too — but any in_progress trips the global gate
    # first, so nothing departs regardless of track.
    _write_card(store, "running-4", status="in_progress", track=4)
    _write_card(store, "rails-5", status="on_rails", track=5, order=0.0,
                repo_path=_ready_repo(tmp_path, "t5"))
    assert picker.pick_next(store.list_cards()) == (None, [])


def test_null_track_singleton_unaffected_by_blocked_null_track(store, tmp_path):
    # A blocked null-track card freezes NOTHING; a null-track candidate departs.
    _write_card(store, "blocked-solo", status="blocked", track=None)
    _write_card(store, "rails-solo", status="on_rails", track=None, order=0.0,
                repo_path=_ready_repo(tmp_path, "solo"))
    card, skipped = picker.pick_next(store.list_cards())
    assert card["slug"] == "rails-solo" and skipped == []


def test_unsealed_card_skipped_loudly(store, tmp_path):
    _write_card(store, "unsealed", sealed=False, order=0.0,
                repo_path=_ready_repo(tmp_path, "u"))
    card, skipped = picker.pick_next(store.list_cards())
    assert card is None
    assert skipped == [("unsealed", "not sealed")]


def test_empty_repo_path_skipped_loudly(store):
    _write_card(store, "no-repo", sealed=True, order=0.0, repo_path="")
    card, skipped = picker.pick_next(store.list_cards())
    assert card is None
    assert skipped == [("no-repo", "no repo_path")]


def test_nonexistent_repo_dir_skipped_loudly(store):
    _write_card(store, "gone", sealed=True, order=0.0, repo_path="~/does/not/exist")
    card, skipped = picker.pick_next(store.list_cards())
    assert card is None
    assert len(skipped) == 1
    slug, reason = skipped[0]
    assert slug == "gone" and "not a directory" in reason


def test_loud_skip_then_a_ready_card_still_departs(store, tmp_path):
    # A legacy sealed-without-repo card is skipped LOUDLY, but a later ready card departs.
    _write_card(store, "legacy", sealed=True, order=0.0, repo_path="")
    _write_card(store, "ready", sealed=True, order=1.0,
                repo_path=_ready_repo(tmp_path, "ready"))
    card, skipped = picker.pick_next(store.list_cards())
    assert card["slug"] == "ready"
    assert skipped == [("legacy", "no repo_path")]   # the bad card is reported, not silent


# ========================================================= repo_probe: classify
def test_repo_probe_git_root(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)          # a .git DIR = a normal clone root
    assert repo_probe.classify(str(root)) == "git_root"


def test_repo_probe_git_root_worktree_dotgit_file(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    (root / ".git").write_text("gitdir: /somewhere/.git/worktrees/wt\n", encoding="utf-8")  # linked worktree
    assert repo_probe.classify(str(root)) == "git_root"


def test_repo_probe_non_git(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert repo_probe.classify(str(plain)) == "non_git"


def test_repo_probe_nested_plain_dir_is_non_git_parent_untouched(tmp_path):
    parent = tmp_path / "parent"
    (parent / ".git").mkdir(parents=True)        # parent IS a repo
    child = parent / "sub" / "leaf"
    child.mkdir(parents=True)                    # a plain folder nested inside the repo
    assert repo_probe.classify(str(child)) == "non_git"   # never the parent's root
    assert repo_probe.classify(str(parent)) == "git_root" # parent classification unchanged
    assert (parent / ".git").is_dir()            # parent's .git untouched (pure, no mutation)


def test_repo_probe_missing(tmp_path):
    assert repo_probe.classify(str(tmp_path / "nope")) == "missing"


# ========================================================= transitions (happy)
def test_depart_on_rails_to_in_progress_stamps_crew_id(store, tmp_path):
    _write_card(store, "go", status="on_rails", sealed=True,
                repo_path=_ready_repo(tmp_path, "go"))
    out = transitions.depart("go", "2026-07-05_0001")
    assert out["status"] == "in_progress"
    assert out["crew_id"] == "2026-07-05_0001"
    assert out["sealed"] is True                 # stamping crew_id does not disturb the seal


def test_block_in_progress_to_blocked_mirrors_verdict(store):
    _write_card(store, "run", status="in_progress")
    out = transitions.block("run", "DECISION: NEEDS_FIX — missing test")
    assert out["status"] == "blocked"
    assert out["verdict"] == "DECISION: NEEDS_FIX — missing test"


def test_auto_return_blocked_to_in_progress(store):
    _write_card(store, "back", status="blocked", verdict="DECISION: NEEDS_FIX — x")
    out = transitions.auto_return("back")
    assert out["status"] == "in_progress"
    assert out["verdict"] == "DECISION: NEEDS_FIX — x"   # verdict carried through the return


def test_ship_in_progress_to_shipped_records_verdict_and_hash(store):
    _write_card(store, "done", status="in_progress")
    out = transitions.ship("done", "DECISION: PASS — landed", merge_hash="abc1234")
    assert out["status"] == "shipped"
    assert out["verdict"] == "DECISION: PASS — landed"
    assert out["merge_hash"] == "abc1234"


def test_ship_defaults_to_branch_ready_empty_hash(store):
    _write_card(store, "branch", status="in_progress")
    out = transitions.ship("branch", "DECISION: PASS — branch ready")
    assert out["status"] == "shipped" and out["merge_hash"] == ""


# ================================================== transitions (wrong-from guards)
# Each row feeds a transition a card in the WRONG from-state (never its correct one):
# depart wants on_rails, block/ship want in_progress, auto_return wants blocked.
@pytest.mark.parametrize("fn, args, from_status", [
    (transitions.depart, ("x", "run-1"), "designing"),
    (transitions.block, ("x", "v"), "on_rails"),
    (transitions.auto_return, ("x",), "in_progress"),
    (transitions.ship, ("x", "v"), "blocked"),
])
def test_transition_wrong_from_state_raises_and_writes_nothing(store, fn, args, from_status):
    _write_card(store, "x", status=from_status)
    with pytest.raises(transitions.ConveyorError):
        fn(*args)
    assert store.read_card("x")["status"] == from_status   # nothing written on a bad guard


def test_transition_on_missing_card_raises(store):
    for call in (
        lambda: transitions.depart("ghost", "run-1"),
        lambda: transitions.block("ghost", "v"),
        lambda: transitions.auto_return("ghost"),
        lambda: transitions.ship("ghost", "v"),
    ):
        with pytest.raises(transitions.ConveyorError):
            call()

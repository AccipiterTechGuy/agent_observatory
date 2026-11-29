"""research_workspace — slug/scaffold/STATUS-parse/rollback unit tests (R1 spec §14 step 2)."""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from observatory import config
from crew import research_workspace as rw


@pytest.fixture
def research_root(tmp_path, monkeypatch):
    root = tmp_path / "Research_main"
    monkeypatch.setattr(config, "RESEARCH_MAIN_DIR", root)
    return root


_NOW = dt.datetime(2026, 6, 10, 15, 42, 12).astimezone()
_R1_ENGINES = {"RS#1": "claude", "RS#2": "codex"}


def _prepare(goal="Compare WebSocket reconnect strategies", **kw):
    return rw.prepare("2026-06-10_0001", goal, dict(_R1_ENGINES), now=_NOW, **kw)


# --- slugify -----------------------------------------------------------------

def test_slugify_basic_and_first_line_only():
    assert rw.slugify("Compare WebSocket reconnect strategies") == \
        "compare-websocket-reconnect-strategies"
    assert rw.slugify("DCA floors!\nsecond line ignored") == "dca-floors"


def test_slugify_cap_strip_fallback():
    assert len(rw.slugify("x" * 300)) <= config.RESEARCH_SLUG_MAX
    assert rw.slugify("--- ?? ---") == "topic"
    assert rw.slugify("") == "topic"
    assert not rw.slugify("aaaa bbbb " * 10).endswith("-")   # cap never leaves a trailing dash


# --- slot/folder mapping -----------------------------------------------------

def test_slot_and_folder_mapping():
    assert rw.slot_of("RS#1") == "1" and rw.slot_of("RS#2") == "2"
    assert rw.slot_of("SY") == "S"
    assert rw.folder_of("RS#1", "claude") == "1_claude"
    assert rw.folder_of("RS#3", "opencode") == "3_opencode"
    assert rw.folder_of("SY", "claude") == "synthesis"   # S row output is always synthesis/


# --- prepare (scaffold) ------------------------------------------------------

def test_prepare_mints_scaffold(research_root):
    plan = _prepare()
    sess = research_root / "compare-websocket-reconnect-strategies_research_2026-06-10_154212"
    assert plan.path == str(sess)
    assert (sess / "1_claude").is_dir() and (sess / "2_codex").is_dir()
    assert (sess / "synthesis").is_dir()
    text = rw.status_path(sess).read_text(encoding="utf-8")
    parsed = rw.parse_status(text)
    assert parsed and parsed["header"]["CREW"] == "2026-06-10_0001"
    assert parsed["header"]["SLOTS"] == "2"
    assert rw.validate_status(parsed, rw.expected_rows(plan.slots))
    assert all(r["status"] == "PENDING" for r in parsed["rows"].values())
    # WorkspacePlan-compatible surface for create()'s downstream plumbing
    assert plan.branch == "" and plan.is_worktree is False and plan.repo_root == ""


def test_prepare_collision_suffix(research_root):
    p1 = _prepare()
    p2 = _prepare()
    assert p1.path != p2.path and p2.path.endswith("-2")


def test_prepare_refuses_escape(research_root, monkeypatch):
    # a symlinked research root must not let the session land outside the real root
    outside = research_root.parent / "outside"
    outside.mkdir()
    research_root.symlink_to(outside)
    plan = _prepare()   # resolves THROUGH the symlink — still contained in realpath root
    assert rw.parse_status(rw.status_path(plan.path).read_text(encoding="utf-8"))


# --- parse/validate ----------------------------------------------------------

def test_parse_tolerates_spacing_order_crlf(research_root):
    plan = _prepare()
    exp = rw.expected_rows(plan.slots)
    text = ("SESSION x\r\nTOPIC t\r\nCREW c\r\nCREATED now\r\nSLOTS 2\r\n"
            "--- rows ---\r\n"
            "S SYNTH synthesis PENDING\r\n"          # reordered + single spaces
            "2 RESEARCH 2_codex DONE\r\n"
            "1 RESEARCH 1_claude PENDING\r\n")
    parsed = rw.parse_status(text)
    assert parsed and rw.validate_status(parsed, exp)
    assert parsed["rows"]["2"]["status"] == "DONE"


def test_parse_rejects_junk_and_duplicates():
    good = "--- rows ---\n1 RESEARCH 1_claude PENDING\n"
    assert rw.parse_status(good)
    assert rw.parse_status(good + "1 RESEARCH 1_claude DONE\n") is None      # dup slot
    assert rw.parse_status(good + "garbage line here\n") is None             # junk row
    assert rw.parse_status("1 RESEARCH 1_claude PENDING\n") is None          # no separator
    assert rw.parse_status("--- rows ---\n1 RESEARCH 1_claude MAYBE\n") is None  # bad enum


def test_validate_rejects_tampering(research_root):
    plan = _prepare()
    exp = rw.expected_rows(plan.slots)
    base = "--- r ---\n1 RESEARCH 1_claude DONE\n2 RESEARCH 2_codex DONE\nS SYNTH synthesis PENDING\n"
    assert rw.validate_status(rw.parse_status(base), exp)
    # missing row / edited folder / edited kind all fail
    assert not rw.validate_status(rw.parse_status(
        "--- r ---\n1 RESEARCH 1_claude DONE\nS SYNTH synthesis PENDING\n"), exp)
    assert not rw.validate_status(rw.parse_status(
        base.replace("2_codex", "2_evil")), exp)
    assert not rw.validate_status(rw.parse_status(
        base.replace("S SYNTH synthesis", "S RESEARCH synthesis")), exp)


# --- rollback ----------------------------------------------------------------

def test_rollback_removes_untouched_scaffold(research_root):
    plan = _prepare()
    rw.rollback(plan)
    assert not (research_root / Path(plan.path).name).exists()


def test_rollback_keeps_dir_once_agent_wrote(research_root):
    plan = _prepare()
    sess = research_root / Path(plan.path).name
    (sess / "1_claude" / "research.md").write_text("findings", encoding="utf-8")
    rw.rollback(plan)
    assert sess.exists() and (sess / "1_claude" / "research.md").exists()


def test_rollback_keeps_dir_on_unexpected_entry(research_root):
    plan = _prepare()
    sess = research_root / Path(plan.path).name
    (sess / "notes.txt").write_text("operator note", encoding="utf-8")
    rw.rollback(plan)
    assert sess.exists()

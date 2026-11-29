"""The ``auto_enroll_owned`` switch — does auto-enroll reach run-owned role panes?

Default OFF keeps the 2026-07-17 ownership ruling exactly as it was (a role pane idling at its
composer is waiting its turn by design). ON, an operator has decided the loop engine should also
revive owned panes — the case the owning engines do NOT recover from: a provider error/limit
banner, where the owning engine just times the turn out.

An EXPLICIT per-pane enrolment must keep working in both directions, and an explicit EXCLUSION must
keep winning when the switch is on.
"""
from loop_engine import enrollment, settings
from loop_engine.models import EngineConfig, PaneSnapshot

OWNED = PaneSnapshot(pane_id="train01", visual_state="idle", command="hermes", agent_kind="hermes",
                     cwd="/home/user/example/.train-worktrees/2026-07-27_0012")
CREW = PaneSnapshot(pane_id="crew01", visual_state="idle", command="codex", agent_kind="codex",
                    cwd="/home/user/x/.crew-worktrees/2026-07-27_0001")
REGISTERED = PaneSnapshot(pane_id="crew02", visual_state="idle", command="codex", agent_kind="codex",
                          cwd="/home/user/sandbox", owned_by="crew")   # registry signal, no worktree cwd
SPACE = PaneSnapshot(pane_id="space01", visual_state="idle", command="codex", agent_kind="codex",
                     cwd="/home/user/project", owned_by="space")
FREE = PaneSnapshot(pane_id="free01", visual_state="idle", command="hermes", agent_kind="hermes",
                    cwd="/home/user/agent_observatory_v1")

ALL = (OWNED, CREW, REGISTERED, SPACE, FREE)


def _cfg(**kw):
    base = dict(enabled=True, auto_enroll=True, continue_word="continue", allowed_words=("continue",))
    base.update(kw)
    return EngineConfig(**base)


def test_default_off_keeps_the_ownership_guard():
    watched = enrollment.watched_ids(ALL, _cfg())
    assert watched == ["free01"]


def test_switch_on_brings_owned_panes_in():
    watched = enrollment.watched_ids(ALL, _cfg(auto_enroll_owned=True))
    assert watched == ["train01", "crew01", "crew02", "space01", "free01"]


def test_explicit_exclusion_still_wins_when_on():
    cfg = _cfg(auto_enroll_owned=True, excluded_panes=frozenset({"train01"}))
    assert "train01" not in enrollment.watched_ids(ALL, cfg)


def test_explicit_enrolment_still_works_when_off():
    cfg = _cfg(enrolled_panes=frozenset({"train01"}))
    assert enrollment.watched_ids(ALL, cfg) == ["train01", "free01"]


def test_master_switch_still_beats_everything():
    cfg = _cfg(enabled=False, auto_enroll_owned=True)
    assert enrollment.watched_ids(ALL, cfg) == []


def test_config_from_dict_defaults_to_off_and_reads_the_flag():
    assert settings.config_from_dict({}).auto_enroll_owned is False
    assert settings.config_from_dict({"auto_enroll_owned": True}).auto_enroll_owned is True
    # a junk value must not crash the loader
    assert settings.config_from_dict({"auto_enroll_owned": "yes"}).auto_enroll_owned is True

from loop_engine import enrollment
from loop_engine.models import EngineConfig, PaneSnapshot


def _panes(*ids, dead=()):
    return [PaneSnapshot(pane_id=i, dead=(i in dead), visual_state="idle") for i in ids]


def test_disabled_watches_nothing():
    cfg = EngineConfig(enabled=False, auto_enroll=True)
    assert enrollment.watched_ids(_panes("a", "b"), cfg) == []
    assert enrollment.is_keep_alive("a", cfg) is False


def test_manual_enroll_only_listed():
    cfg = EngineConfig(enabled=True, auto_enroll=False, enrolled_panes=frozenset({"a"}))
    assert enrollment.watched_ids(_panes("a", "b"), cfg) == ["a"]
    assert enrollment.is_keep_alive("a", cfg) and not enrollment.is_keep_alive("b", cfg)


def test_auto_enroll_excludes_only_excluded():
    cfg = EngineConfig(enabled=True, auto_enroll=True, excluded_panes=frozenset({"b"}))
    assert enrollment.watched_ids(_panes("a", "b", "c"), cfg) == ["a", "c"]


def test_dead_panes_drop():
    cfg = EngineConfig(enabled=True, auto_enroll=True)
    assert enrollment.watched_ids(_panes("a", "b", dead={"b"}), cfg) == ["a"]


def test_stale_ids_are_inert():
    # enrolled id that no longer matches a live pane simply never appears — choice not destroyed
    cfg = EngineConfig(enabled=True, auto_enroll=False, enrolled_panes=frozenset({"gone", "a"}))
    assert enrollment.watched_ids(_panes("a"), cfg) == ["a"]

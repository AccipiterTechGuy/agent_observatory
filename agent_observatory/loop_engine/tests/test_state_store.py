import json

from loop_engine import state_store
from loop_engine.models import PaneRecord


def _use_tmp(monkeypatch, tmp_path):
    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))


def test_round_trip(monkeypatch, tmp_path):
    _use_tmp(monkeypatch, tmp_path)
    recs = {"p1": PaneRecord(pane_id="p1", matched_rule="rate_limit", retry_count=2,
                             next_retry_at=1234.0, recent_fires=(1.0, 2.0))}
    state_store.save(recs, revision=3)
    back = state_store.load()
    assert back["p1"].matched_rule == "rate_limit"
    assert back["p1"].retry_count == 2
    assert back["p1"].next_retry_at == 1234.0
    assert back["p1"].recent_fires == (1.0, 2.0)


def test_missing_file_is_empty(monkeypatch, tmp_path):
    _use_tmp(monkeypatch, tmp_path)
    assert state_store.load() == {}


def test_corrupt_file_degrades(monkeypatch, tmp_path):
    _use_tmp(monkeypatch, tmp_path)
    state_store.state_path().parent.mkdir(parents=True, exist_ok=True)
    state_store.state_path().write_text("{not json", encoding="utf-8")
    assert state_store.load() == {}


def test_corrupt_field_types_are_coerced(monkeypatch, tmp_path):
    # a hand-edited/corrupt state.json with wrong types must degrade safely, not crash a later tick
    _use_tmp(monkeypatch, tmp_path)
    state_store.state_path().parent.mkdir(parents=True, exist_ok=True)
    state_store.state_path().write_text(json.dumps({"panes": {"p1": {
        "next_retry_at": "soon", "recent_fires": ["x", 2.0, None], "retry_count": "bad",
        "incident_state": "garbage",
    }}}), encoding="utf-8")
    recs = state_store.load()
    assert recs["p1"].next_retry_at is None
    assert recs["p1"].recent_fires == (2.0,)
    assert recs["p1"].retry_count == 0
    assert recs["p1"].incident_state == "idle"


def test_atomic_write_leaves_no_tmp(monkeypatch, tmp_path):
    _use_tmp(monkeypatch, tmp_path)
    state_store.save({"p1": PaneRecord(pane_id="p1")})
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".state.")]
    assert leftovers == []
    assert json.loads(state_store.state_path().read_text(encoding="utf-8"))["panes"]["p1"]["pane_id"] == "p1"

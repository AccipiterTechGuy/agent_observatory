import sys
import types

from loop_engine import sender


def _fake_actions(monkeypatch, recorder):
    mod = types.ModuleType("observatory.actions")
    def send_to_pane_by_id(pane_id, text="", key=None, enter=False):
        recorder.append((pane_id, text, enter))
        return {"ok": True}
    mod.send_to_pane_by_id = send_to_pane_by_id
    pkg = sys.modules.get("observatory") or types.ModuleType("observatory")
    monkeypatch.setitem(sys.modules, "observatory", pkg)
    monkeypatch.setitem(sys.modules, "observatory.actions", mod)
    monkeypatch.setattr(pkg, "actions", mod, raising=False)


def test_non_allowlisted_word_refused():
    res = sender.send_word("p1", "destroy", ["continue"])
    assert res["ok"] is False and res["sent"] is False and res["reason"] == "not_allowlisted"


def test_dry_run_does_not_send(monkeypatch):
    calls = []
    _fake_actions(monkeypatch, calls)
    res = sender.send_word("p1", "continue", ["continue"], dry_run=True)
    assert res["ok"] is True and res["sent"] is False and res["reason"] == "dry_run"
    assert calls == []                         # never touched the terminal


def test_real_send_uses_enter_true(monkeypatch):
    calls = []
    _fake_actions(monkeypatch, calls)
    res = sender.send_word("p1", "continue", ["continue", "proceed"])
    assert res["ok"] and res["sent"]
    assert calls == [("p1", "continue", True)]  # exactly one allowlisted word, enter=True

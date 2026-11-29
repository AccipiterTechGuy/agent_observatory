"""suitectl.py `update` subcommand wiring (train card: observatory self-update).

``run_update`` itself (the git/deps/restart sequencing) is proven against a real fixture
remote in ``tests/test_selfupdate.py``; this file only proves the CLI plumbing — that
``suitectl.py update`` parses its flags and passes them through, and maps
refused/failed/ok onto the right exit code (a refusal is NOT a plain failure: scripts
polling exit codes need to tell "nothing to do, on purpose" from "something broke").
"""
from __future__ import annotations

import suitectl
from suite_control import selfupdate


class _Result:
    def __init__(self, *, ok, refused, reason=None):
        self.ok = ok
        self.refused = refused
        self.reason = reason


def _install(monkeypatch, tmp_path, result):
    def fake(config, *, manager=None, tiers=None, offline=False, strict=False,
             desktop_dir=None, output=print):
        fake.calls.append({"root": config.root, "tiers": tiers, "offline": offline,
                           "strict": strict, "desktop_dir": desktop_dir})
        return result
    fake.calls = []
    monkeypatch.setattr(selfupdate, "run_update", fake)
    # these tests may themselves run in an observatory pane (crew / train agents do)
    monkeypatch.setattr(selfupdate, "inside_ptyd_pane", lambda: False)
    return fake


def test_update_refuses_inside_an_observatory_pane_before_touching_anything(
        tmp_path, monkeypatch, capsys):
    """Its restart stops ptyd, which would close the pane running it and kill the update
    before the suite is started again."""
    fake = _install(monkeypatch, tmp_path, _Result(ok=True, refused=False))
    monkeypatch.setattr(selfupdate, "inside_ptyd_pane", lambda: True)
    rc = suitectl.main(["--root", str(tmp_path), "update"])
    assert rc == 3
    assert fake.calls == []
    err = capsys.readouterr().err
    assert "observatory pane" in err and "Update now" in err


def test_update_ok_exits_zero_and_plumbs_flags(tmp_path, monkeypatch):
    fake = _install(monkeypatch, tmp_path, _Result(ok=True, refused=False))
    rc = suitectl.main(["--root", str(tmp_path), "update", "--tier", "voice",
                        "--offline", "--desktop-dir", str(tmp_path / "desk")])
    assert rc == 0
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["tiers"] == ["voice"]
    assert call["offline"] is True
    assert call["desktop_dir"] == tmp_path / "desk"


def test_update_failure_exits_one(tmp_path, monkeypatch, capsys):
    _install(monkeypatch, tmp_path, _Result(ok=False, refused=False))
    rc = suitectl.main(["--root", str(tmp_path), "update"])
    assert rc == 1


def test_update_refused_exits_three_and_reports_reason(tmp_path, monkeypatch, capsys):
    _install(monkeypatch, tmp_path, _Result(ok=False, refused=True, reason="working tree is dirty"))
    rc = suitectl.main(["--root", str(tmp_path), "update"])
    assert rc == 3
    assert "working tree is dirty" in capsys.readouterr().err


def test_update_default_tiers_is_none(tmp_path, monkeypatch):
    fake = _install(monkeypatch, tmp_path, _Result(ok=True, refused=False))
    rc = suitectl.main(["--root", str(tmp_path), "update"])
    assert rc == 0
    assert fake.calls[0]["tiers"] is None
    assert fake.calls[0]["desktop_dir"] is None


def test_install_command_still_uses_installer_update_directly(tmp_path, monkeypatch):
    """`install` must NOT be rerouted through the new self-update pipeline — it never
    touches git, only the transactional venv/asset machinery (unchanged behavior)."""
    called = {}

    class _FakeInstaller:
        def __init__(self, config, manager=None):
            called["init"] = True

        def install(self, tiers, offline=False, strict=False):
            called["install"] = (tiers, offline, strict)
            return type("R", (), {"ok": True, "core_ok": True})()

    monkeypatch.setattr("suite_control.install.Installer", _FakeInstaller)
    run_update_spy = _install(monkeypatch, tmp_path, _Result(ok=True, refused=False))

    rc = suitectl.main(["--root", str(tmp_path), "install"])
    assert rc == 0
    assert "install" in called
    assert run_update_spy.calls == []  # the git-pull pipeline was never touched

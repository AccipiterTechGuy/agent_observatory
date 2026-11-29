"""Crew-train calibration error slot: the store + depart_panes wiring that feeds the /train window."""
from conveyor_engine import panel_error_antigravity as panel_error, panes


def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE", str(tmp_path / "calib.json"))


def test_record_read_clear_roundtrip(tmp_path, monkeypatch):
    _iso(tmp_path, monkeypatch)
    assert panel_error.read() is None                      # empty slot -> None
    panel_error.record(kind="model_no_match",
                       detail="'Foo' not in picker — no match, needs calibration",
                       role="CO", runtime="antigravity", model="Foo", run_id="r1")
    e = panel_error.read()
    assert e and e["kind"] == "model_no_match" and e["model"] == "Foo" and e["role"] == "CO"
    assert "needs calibration" in e["detail"] and e["at"]
    panel_error.clear()
    assert panel_error.read() is None


class _FailModelTransport:
    """Transport whose antigravity /model setup send FAILS (no-match); everything else succeeds."""
    def __init__(self):
        self.sent = []

    def spawn(self, *, role, runtime, cwd):
        return panes.PaneHandle(role=role, runtime=runtime, session_id=f"s:{role}", cwd=cwd)

    def wait_ready(self, handle, **_k):
        return True

    def send(self, handle, text, *, kind="brief"):
        self.sent.append((handle.role, kind, text))
        if kind == "setup" and text.strip().lower().startswith("/model"):
            return {"ok": False, "error": "model 'Foo' not in picker"}
        return {"ok": True, "sent": True}

    def read_tail(self, handle, lines=40):
        return ""

    def close(self, handle):
        return {"ok": True}


def test_depart_records_calibration_on_model_no_match(tmp_path, monkeypatch):
    _iso(tmp_path, monkeypatch)
    cfg = {"agents": {"antigravity": {"setup_template": ["/model {model}"]}}}
    card = {"loadout": {"CO": {"agent": "antigravity", "model": "Foo"}}}
    run = {"run_id": "r1", "workspace": "/w", "branch": "b"}
    panes.depart_panes(card, run, _FailModelTransport(), cfg=cfg, briefing_for=lambda *a: "brief")
    e = panel_error.read()
    assert e and e["kind"] == "model_no_match"
    assert e["role"] == "CO" and e["model"] == "Foo" and "needs calibration" in e["detail"]


class _CodexFailTransport:
    """Transport whose codex /model picker FAILS (no-match); records the effort it received."""
    def __init__(self):
        self.sent = []

    def spawn(self, *, role, runtime, cwd):
        return panes.PaneHandle(role=role, runtime=runtime, session_id=f"s:{role}", cwd=cwd)

    def wait_ready(self, handle, **_k):
        return True

    def send(self, handle, text, *, kind="brief", effort=None):
        self.sent.append((handle.role, kind, text, effort))
        if kind == "setup" and text.strip().lower().startswith("/model"):
            return {"ok": False, "error": "'gpt-9-imaginary' not in picker"}
        return {"ok": True, "sent": True}

    def read_tail(self, handle, lines=40):
        return ""

    def close(self, handle):
        return {"ok": True}


def test_depart_records_calibration_on_codex_model_no_match(tmp_path, monkeypatch):
    # A codex model the picker no longer offers must still record the departure calibration error,
    # and the sealed effort must ride ALONG the /model setup send (there is no separate /effort line).
    _iso(tmp_path, monkeypatch)
    cfg = {"agents": {"codex": {"setup_template": ["/model {model}"]}}}
    card = {"loadout": {"AU": {"agent": "codex", "model": "gpt-9-imaginary", "effort": "high"}}}
    run = {"run_id": "rc", "workspace": "/w", "branch": "b"}
    t = _CodexFailTransport()
    panes.depart_panes(card, run, t, cfg=cfg, briefing_for=lambda *a: "brief")
    e = panel_error.read()
    assert e and e["kind"] == "model_no_match"
    assert e["role"] == "AU" and e["model"] == "gpt-9-imaginary" and "needs calibration" in e["detail"]
    # the effort travelled on the /model setup send (not a dropped/separate line)
    model_sends = [s for s in t.sent if s[1] == "setup" and s[2].startswith("/model")]
    assert model_sends and model_sends[0][3] == "high"


def test_depart_clears_stale_calibration_on_clean_run(tmp_path, monkeypatch):
    _iso(tmp_path, monkeypatch)
    panel_error.record(kind="model_no_match", detail="old", role="CO")   # stale error present

    class _OK(_FailModelTransport):
        def send(self, handle, text, *, kind="brief"):
            self.sent.append((handle.role, kind, text))
            return {"ok": True, "sent": True}

    cfg = {"agents": {"claude": {"setup_template": ["/model {model}"]}}}
    card = {"loadout": {"CO": {"agent": "claude", "model": "opus"}}}
    run = {"run_id": "r2", "workspace": "/w", "branch": "b"}
    panes.depart_panes(card, run, _OK(), cfg=cfg, briefing_for=lambda *a: "brief")
    assert panel_error.read() is None        # a clean departure leaves the slot empty (window hidden)


def test_clear_calibrated_resolves_only_that_runtimes_calibration_slots(tmp_path, monkeypatch):
    # An operator calibrating codex answers every lane's open codex "needs calibration" window —
    # and ONLY those: another runtime's slot and a non-calibration kind (a failed pre-flight) stay.
    _iso(tmp_path, monkeypatch)
    panel_error.record(kind="model_no_match", detail="a", runtime="codex", lane=1)
    panel_error.record(kind="model_no_match", detail="b", runtime="claude", lane=2)
    panel_error.record(kind="preflight_failed", detail="c", runtime="codex", lane=3)
    panel_error.clear_calibrated("codex")
    assert panel_error.read(1) is None                       # codex model_no_match: resolved
    assert panel_error.read(2)["detail"] == "b"              # claude's slot untouched
    assert panel_error.read(3)["detail"] == "c"              # not a switch-surface kind: untouched
    panel_error.clear_calibrated("")                         # no runtime named = no-op, never a sweep
    assert panel_error.read(2) and panel_error.read(3)


def test_confirm_stage_miss_never_opens_the_needs_calibration_window(tmp_path, monkeypatch):
    # run 2026-10-02_0007: codex's picker FOUND gpt-6-luna and the AU ran on it, but the read-back
    # confirmation missed — which used to raise "Model not found — needs calibration" (no remedy).
    # A recalibration cannot fix an unconfirmed pick, so the window stays shut; the run's log says it.
    _iso(tmp_path, monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    from conveyor_engine import runs
    runs.log_path("rd").parent.mkdir(parents=True, exist_ok=True)

    class _ConfirmMiss(_CodexFailTransport):
        def send(self, handle, text, *, kind="brief", effort=None):
            if kind == "setup" and text.strip().lower().startswith("/model"):
                return {"ok": False, "stage": "confirm", "model": "gpt-6-luna", "effort": "low",
                        "error": "model/effort picked in the picker, but the pane never confirmed the change"}
            return {"ok": True, "sent": True}

    cfg = {"agents": {"codex": {"setup_template": ["/model {model}"]}}}
    card = {"loadout": {"AU": {"agent": "codex", "model": "gpt-6-luna", "effort": "low"}}}
    run = {"run_id": "rd", "workspace": "/w", "branch": "b", "lane": 3}
    panes.depart_panes(card, run, _ConfirmMiss(), cfg=cfg, briefing_for=lambda *a: "brief")
    assert panel_error.read() is None and panel_error.read(3) is None
    log = runs.log_path("rd").read_text(encoding="utf-8")
    assert "AU setup: codex /model gpt-6-luna was picked, but the pane never confirmed" in log

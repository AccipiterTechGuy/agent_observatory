from loop_engine import runner
from loop_engine.decisions import Verdict
from loop_engine.models import (EngineConfig, PaneSnapshot, Rule, RuleSet,
                                compile_match_patterns)


def _ruleset():
    err = Rule(name="rate_limit", category="x", action="continue", match=("rate limit",),
               _compiled=compile_match_patterns(("rate limit",), False))
    return RuleSet(errors=(err,))


def _deps(monkeypatch, tmp_path, *, panes, tail_by_sid, stat_by_sid, config, send_calls, reads):
    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))

    def gather():
        return panes

    def read_tail(sid):
        reads.append(sid)
        return tail_by_sid.get(sid, "")

    def stat(sid):
        return stat_by_sid.get(sid, {"size": 0, "mtime": 0.0, "exists": True})

    def send(pane_id, word, allowed, dry_run):
        send_calls.append((pane_id, word, dry_run))
        return {"ok": True, "sent": (not dry_run)}

    return runner.Deps(gather_panes=gather, read_tail=read_tail, stat=stat,
                       load_config=lambda: config, send=send, now=lambda: 1000.0)


def test_error_on_idle_sends_and_persists(monkeypatch, tmp_path):
    panes = [PaneSnapshot("p1", visual_state="idle")]
    reads, sends = [], []
    cfg = EngineConfig(enabled=True, auto_enroll=True, dry_run=False, continue_word="continue", allowed_words=("continue",))
    deps = _deps(monkeypatch, tmp_path, panes=panes, tail_by_sid={"p1": "Error: rate limit"},
                 stat_by_sid={"p1": {"size": 10, "mtime": 1.0}}, config=cfg,
                 send_calls=sends, reads=reads)
    records, ram = {}, {}
    out = runner.run_tick(deps, _ruleset(), records, ram)
    assert out[0].verdict is Verdict.SEND
    assert sends == [("p1", "continue", False)]
    assert records["p1"].retry_count == 1                  # register_fire ran
    assert records["p1"].match_fingerprint is not None     # anti-retrigger armed
    from loop_engine import state_store
    assert state_store.state_path().exists()               # dirty → persisted


def test_two_phase_gate_skips_unchanged_read(monkeypatch, tmp_path):
    panes = [PaneSnapshot("p1", visual_state="idle")]
    reads, sends = [], []
    cfg = EngineConfig(enabled=True, auto_enroll=True)
    deps = _deps(monkeypatch, tmp_path, panes=panes, tail_by_sid={"p1": "all clean here"},
                 stat_by_sid={"p1": {"size": 5, "mtime": 1.0}}, config=cfg,
                 send_calls=sends, reads=reads)
    records, ram = {}, {}
    runner.run_tick(deps, _ruleset(), records, ram)   # first sight → reads
    runner.run_tick(deps, _ruleset(), records, ram)   # unchanged stat+state → must NOT read again
    assert reads == ["p1"]                              # exactly one read across two ticks


def test_dry_run_advances_state_but_never_types(monkeypatch, tmp_path):
    panes = [PaneSnapshot("p1", visual_state="idle")]
    reads, sends = [], []
    cfg = EngineConfig(enabled=True, auto_enroll=True, dry_run=True, allowed_words=("continue",))
    deps = _deps(monkeypatch, tmp_path, panes=panes, tail_by_sid={"p1": "rate limit"},
                 stat_by_sid={"p1": {"size": 9, "mtime": 1.0}}, config=cfg,
                 send_calls=sends, reads=reads)
    records, ram = {}, {}
    out = runner.run_tick(deps, _ruleset(), records, ram)
    assert out[0].verdict is Verdict.SEND
    assert sends == [("p1", "continue", True)]          # asked WITH dry_run=True (sender no-ops)
    # dry_run faithfully models live: state advances + fingerprint locks so it won't re-emit forever
    assert records["p1"].retry_count == 1
    assert records["p1"].match_fingerprint is not None
    # second tick: screen unchanged → the two-phase gate skips the read entirely (no re-SEND)
    out2 = runner.run_tick(deps, _ruleset(), records, ram)
    assert out2[0].verdict is Verdict.SKIP and out2[0].reason == "unchanged"
    assert records["p1"].retry_count == 1               # did not advance again


def test_stop_quiesces_pane(monkeypatch, tmp_path):
    # a safety STOP must lock the fingerprint + clear next_retry_at so it isn't re-STOPped every tick
    panes = [PaneSnapshot("p1", visual_state="idle")]
    reads, sends = [], []
    cfg = EngineConfig(enabled=True, auto_enroll=True, allowed_words=("continue",))
    deps = _deps(monkeypatch, tmp_path, panes=panes, tail_by_sid={"p1": "rate limit\n$ rm -rf /"},
                 stat_by_sid={"p1": {"size": 12, "mtime": 1.0}}, config=cfg,
                 send_calls=sends, reads=reads)
    records, ram = {}, {}
    out = runner.run_tick(deps, _ruleset(), records, ram)
    assert out[0].verdict is Verdict.STOP and out[0].reason.startswith("safety_scan")
    assert sends == []                                  # never typed
    assert records["p1"].match_fingerprint is not None  # quiesced (anti-re-STOP)
    assert records["p1"].next_retry_at is None


def test_prompt_gate_blocks_send_via_injected_is_prompt(monkeypatch, tmp_path):
    panes = [PaneSnapshot("p1", visual_state="idle")]
    reads, sends = [], []
    cfg = EngineConfig(enabled=True, auto_enroll=True, allowed_words=("continue",))
    deps = _deps(monkeypatch, tmp_path, panes=panes, tail_by_sid={"p1": "rate limit — continue? [y/N]"},
                 stat_by_sid={"p1": {"size": 9, "mtime": 1.0}}, config=cfg,
                 send_calls=sends, reads=reads)
    deps.is_prompt = lambda tail: True                  # injected prompt detector fires
    records, ram = {}, {}
    out = runner.run_tick(deps, _ruleset(), records, ram)
    assert out[0].verdict is Verdict.SKIP and out[0].reason == "prompt_gate"
    assert sends == []


def test_disabled_does_nothing(monkeypatch, tmp_path):
    panes = [PaneSnapshot("p1", visual_state="idle")]
    reads, sends = [], []
    cfg = EngineConfig(enabled=False)
    deps = _deps(monkeypatch, tmp_path, panes=panes, tail_by_sid={"p1": "rate limit"},
                 stat_by_sid={"p1": {"size": 9, "mtime": 1.0}}, config=cfg,
                 send_calls=sends, reads=reads)
    records, ram = {}, {"stale": {}}
    assert runner.run_tick(deps, _ruleset(), records, ram) == []
    assert reads == [] and sends == [] and ram == {}    # off → no work, ram cleared

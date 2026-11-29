import json

from loop_engine import incidents
from loop_engine.decisions import Decision


def test_send_is_logged(monkeypatch, tmp_path):
    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))
    incidents.append(Decision.send("p1", "continue", "rate_limit", matched_text="rate limit"),
                     now=100.0, command="claude")
    rows = [json.loads(l) for l in incidents.incidents_path().read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["verdict"] == "send" and rows[0]["rule"] == "rate_limit"
    assert rows[0]["command"] == "claude" and rows[0]["word"] == "continue"


def test_skip_and_noop_not_logged(monkeypatch, tmp_path):
    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))
    incidents.append(Decision.skip("p1", "busy"), now=1.0)
    incidents.append(Decision.noop("p1"), now=2.0)
    assert not incidents.incidents_path().exists()


def test_stop_logged_but_wait_and_watch_are_not(monkeypatch, tmp_path):
    # WAIT/WATCH are transient per-tick states (a pane can sit in WAIT for hours) — not logged, so
    # the incident log can't flood during a long wait window.
    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))
    incidents.append(Decision.stop("p1", "loop_protection", rule="r"), now=1.0)
    incidents.append(Decision.wait("p1", "r", 500.0), now=2.0)
    incidents.append(Decision.watch("p1", "native_retry_active", rule="r"), now=3.0)
    rows = [json.loads(l) for l in incidents.incidents_path().read_text(encoding="utf-8").splitlines()]
    assert {r["verdict"] for r in rows} == {"stop"}

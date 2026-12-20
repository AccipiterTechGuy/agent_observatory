"""A role out of quota MID-TURN is not the train's business (operator rule 2026-12-19).

Run 2026-12-18_0001: the AU's codex hit its usage limit mid-turn. The train used to read the
banner itself and HOLD the run (``⛔ WAITING FOR QUOTA``) until the reset; held, it looked only for
an operator ruling, a STOP or the reset time — so the PASS codex filed after the operator typed
``continue`` sat unread until a ruling. The train now has no mid-turn quota check: the turn goes on
waiting for the role's entry, the loop engine (which watches train panes too) sends the keep-going
word at the reset, and the role's verdict ends the turn as any verdict does.
"""
from datetime import datetime

import pytest

from test_popup_guard import env_loop  # noqa: F401 — the loop-level tests' environment

#: The AU pane as it stood when the train finally read it (2026-12-19 17:34), scrubbed: the
#: usage-limit banner over codex's empty box. The guard sees no pop-up on it.
LIMIT_SCREEN = (
    "• All seven documented command blocks now pass verbatim.\n"
    "    ▸ Ran rg '^\\[[0-9]+/190\\]' build.log | tail -5; git rev-parse HEAD\n"
    "■ You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
    "https://chatgpt.com/settings/usage\n"
    "to purchase more credits or try again at 10:24 PM.\n"
    + "─" * 120 + "\n› Ask Codex to do anything\n" + "─" * 120 + "\n"
    "  gpt-6.2-sol high · ~/project · Audit session\n  ← for agents · ? for shortcuts\n")
AT_1734 = datetime(2026, 12, 19, 17, 34).timestamp()
AT_2227 = datetime(2026, 12, 19, 22, 27).timestamp()


class _Clock:
    def __init__(self, t: float, step: float):
        self.t, self.step = t, step

    def now(self) -> float:
        return self.t

    def sleep(self) -> None:
        self.t += self.step


def test_the_screen_is_a_used_up_quota_and_no_popup():
    """The precondition: the old train held on exactly this screen (its quota reader still reads it
    as a used-up quota — the send-time path keeps that reader), and the guard sees no pop-up."""
    from common import popups
    from conveyor_engine import quota
    assert popups.detect(LIMIT_SCREEN, "codex").state == "none"
    q = quota.used_up_quota(LIMIT_SCREEN, "codex", now=AT_1734)
    assert q is not None and q.rule == "codex_cli_session_limit_with_clock_reset"


@pytest.mark.parametrize("verdict_after_s", [600.0, 5 * 3600.0])
def test_a_midturn_usage_limit_never_holds_and_the_late_verdict_goes_on(
        env_loop, monkeypatch, verdict_after_s):
    """The AU's turn message lands, its CLI shows the limit banner and files nothing. The train
    neither holds nor types into it; when the role files PASS (after the loop engine's continue,
    early or at the reset) the run goes on to the SU and ships — no hold, no ruling needed."""
    import train_store as ts
    from conveyor_engine import loop, runs
    from observatory import config
    from test_conveyor_hold_resume import HoldDriver
    from test_conveyor_loop import FakeSensor, _ctx, _depart, _write_card
    # the live turn limits (operator settings: 24 h), not the loop suite's fast 30 s / 120 s
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 86400.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 86400.0)
    _write_card(ts, "qnohold")
    rid = "2026-12-19_0901"
    _depart(env_loop, "qnohold", rid)

    class _Drv(HoldDriver):
        limited = False

        def nudge(self, role, text):
            if role == "AU" and not _Drv.limited and "AU" in self.script:
                _Drv.limited = True                  # the turn message lands, then the limit
                self.calls.append((role, text))
                return {"ok": True, "sent": True,
                        "delivery": {"delivered": True, "line": "DELIVERED"}}
            if role == "AU" and _Drv.limited:
                self.calls.append((role, text))      # a re-nudge into the limited pane: no reply
                return {"ok": True, "sent": True,
                        "delivery": {"delivered": True, "line": "DELIVERED"}}
            return super().nudge(role, text)

        def screen(self, role):
            return LIMIT_SCREEN if role == "AU" and _Drv.limited else ""

    drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                     "SU": [("verdict", "PASS", "ok")]})
    clock = _Clock(AT_1734, step=60.0)
    held: list = []
    state = {"limited_at": None}

    def _sleep(*_a):
        clock.sleep()
        held.append(runs.is_held(rid))
        if _Drv.limited and state["limited_at"] is None:
            state["limited_at"] = clock.t
        if (_Drv.limited and state["limited_at"] is not None
                and clock.t - state["limited_at"] >= verdict_after_s):
            _Drv.limited = False                     # the loop engine's continue went in…
            drv._respond("AU")                       # …and the role files its verdict
            state["limited_at"] = float("inf")
        assert clock.t < AT_1734 + 86400, "the turn never ended"

    eng = loop.ConveyorLoop(card=ts.read_card("qnohold"), ctx=_ctx(env_loop, rid), driver=drv,
                            sensor=FakeSensor(), clock=clock.now, sleep=_sleep)
    assert eng.run() == loop.SHIPPED
    assert not any(held), "the run was HELD on a mid-turn usage limit"
    log = runs.log_path(rid).read_text(encoding="utf-8")
    for absent in ("WAITING FOR QUOTA", "ENGINE ERROR", "OPERATOR RULING", "turn timeout"):
        assert absent not in log, absent
    assert "DECISION: PASS" in log
    assert runs.read_run(rid).get("hold") in (None, {}), runs.read_run(rid).get("hold")

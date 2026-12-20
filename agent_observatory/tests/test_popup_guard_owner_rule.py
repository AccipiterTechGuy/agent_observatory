"""Owner rule (2026-12-15): ONLY A RECOGNISED POP-UP changes what an automated sender does.

A screen the guard does not recognise (``unknown``) is no error and no hold: the engine sends its
message and presses Enter as normal, and the delivery gate judges whether it went. Still stopped:
a recognised pop-up the gate may not answer, and the train's OWN text it no longer counts as its
own. Run 2026-12-15_0001 was held 40 min on antigravity's redraw tear: a fragment of the reply
(``> sed; CHECKL``) painted into the input-box row read as "a draft the suite did not type".
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

from common import popups
from test_popup_guard import live_pane, _depart_co  # noqa: F401 — the real gates over a scripted pane

_FIX = Path(__file__).parent / "fixtures" / "popups"
TEAR = (_FIX / "antigravity_2026-12-15_redraw_tear_in_box.txt").read_text(encoding="utf-8")


def test_the_default_is_the_owner_rule():
    assert popups.UNKNOWN_BLOCKS is False


class TestTheAntigravityRedrawTear:
    def test_it_still_reads_unknown_but_does_not_block(self):
        v = popups.detect(TEAR, "antigravity")
        assert v.state == "unknown" and "sed; CHECKL" in v.draft
        assert v.blocks is False

    def test_the_funnel_lets_the_turn_and_its_enter_through(self):
        v = popups.detect(TEAR, "antigravity")
        assert popups.automated_send_refusal(v, text="Your turn on coding session") == ""
        assert popups.automated_send_refusal(v, keys=("Enter",)) == ""

    def test_the_answerer_presses_nothing_and_reports_clear(self):
        pressed = []
        res = popups.answer(lambda: TEAR, lambda k, v: pressed.append(k), runtime="antigravity",
                            ready=lambda _s: True, sleep=lambda _s: None, first_screen=TEAR)
        assert res.ok and res.blocked is None and pressed == []


class TestWhatStillStops:
    def test_a_recognised_popup_still_blocks(self):
        v = popups.detect(_upsell(), "claude")
        assert v.state == "known" and v.blocks
        assert popups.automated_send_refusal(v, text="/model opus").startswith("refused")

    def test_the_trains_own_text_it_no_longer_counts_still_blocks(self):
        v = dataclasses.replace(popups.detect(TEAR, "antigravity"), own_text="forgotten at 08:55")
        assert v.blocks
        assert popups.automated_send_refusal(v, text="x").startswith("refused")

    def test_a_screen_that_could_not_be_read_still_blocks(self):
        assert popups.View(state="unreadable").blocks


class TestThroughTheRealGates:
    """The UNKNOWN claude menu that used to refuse at every gate now passes every gate."""

    def test_the_send_gate_sends_the_turn(self, live_pane):
        from conveyor_engine import panes
        pane, handle = live_pane("UNKNOWN", popup_state="ASKING")
        assert panes.LiveTransport().clear_popups(handle) is None
        panes.LiveTransport().send(handle, "Your turn: continue", kind="turn")
        assert pane.bytes, "the turn never reached the pane"

    def test_the_funnel_writes_automated_text(self, live_pane):
        from observatory import actions
        pane, _h = live_pane("UNKNOWN")
        r = actions.send_to_pane_by_id("fake-claude", text="hello", enter=True)
        assert r.get("popup_guard") != "refused" and pane.bytes

    def test_the_mid_turn_poll_does_not_stop_the_turn(self, live_pane):
        from conveyor_engine import loop, panes
        pane, handle = live_pane("UNKNOWN")
        assert popups.detect(pane.screen, "claude").state == "unknown"
        drv = loop.LiveDriver(panes.LiveTransport(), {"CO": handle})
        assert not popups.detect(drv.screen("CO"), "claude").blocks


def _upsell() -> str:
    from test_popup_guard import UPSELL
    return UPSELL


class TestTheDeliveryGate:
    """After the send, an unknown screen is no "pop-up" verdict: the gate judges by its signs."""

    def test_an_unknown_menu_after_the_send_is_not_a_popup_verdict(self):
        from test_popup_guard import UNKNOWN
        state, _why = popups.delivery_verdict(UNKNOWN, "Your turn: continue", "claude",
                                              before=UNKNOWN)
        assert state != "popup"

    def test_a_recognised_popup_after_the_send_still_is(self):
        state, _why = popups.delivery_verdict(_upsell(), "Your turn: continue", "claude",
                                              before=_upsell())
        assert state == "popup"

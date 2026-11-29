"""Antigravity's model step through the REAL funnel and pop-up guard (owner, 2026-11-29).

``/model <model> (<Effort>)`` + Enter, then ``/effort`` separately. agy 1.5.20 draws its own rows
under the box for a typed ``/model <text>``; the guard reads them as the box's own completion only
when agy lights exactly the typed row. Only ptyd and the screen are scripted here: every key goes
through ``actions.send_to_pane_by_id`` and the guard's own reads (audit 2026-11-29, finding 6)."""
from unittest import mock

import pytest

from common import popups
from conveyor_engine import panes
from observatory import actions, holo_terminal

ROWS = {"Gemini 3.8 Flash (High)": "gemini-3.8-flash-high",
        "Gemini 3.8 Flash (Medium)": "gemini-3.8-flash-medium",
        "Gemini 3.8 Flash (Low)": "gemini-3.8-flash-low",
        "Gemini 4 Neon (High)": "gemini-4-neon-high",
        "Gemini 4 Neon (Low)": "gemini-4-neon-low"}
CAL = {"agents": {"antigravity": {"efforts_by_model": {
    "Gemini 3.8 Flash": ["low", "medium", "high"], "Gemini 4 Neon": ["low", "high"]}}}}


def _run(model, effort, *, cal=CAL, near=False, current=None):
    """``(result, keys, box)`` — ``near``: agy also lists rows NEAR an unknown name (lit first);
    ``current``: the row agy has saved already (it answers "Model already set to")."""
    st = {"box": "", "said": [], "keys": [], "current": current}

    def screen():
        rows = []
        if st["box"].startswith("/model "):
            arg = st["box"][7:].lower()
            hits = [(d, i) for d, i in ROWS.items()
                    if d.lower().startswith(arg) or (near and arg.split(" (")[0] in d.lower())]
            rows = [(">" if k == 0 else " ") + f" {d:<28}{i}" for k, (d, i) in enumerate(hits)]
            if hits:
                rows += ["  ↑/↓ Navigate · enter Select · tab Complete",
                         " " * 70 + "auto · Gemini 4 Neon · low"]
        return "\n".join(["Antigravity CLI 1.5.20", *st["said"], "─" * 60, f"> {st['box']}",
                          "─" * 60, *rows])

    def write(_sid, data, **_kw):
        st["keys"].append(data)
        if data == b"\x15":
            st["box"] = ""
        elif data == b"\r":
            arg = st["box"][7:]
            hits = [d for d in ROWS if d.lower().startswith(arg.lower())]
            if hits:
                already = st.get("current") == hits[0]
                st["said"].append(f"  ⎿  Model {'already ' if already else ''}set to {hits[0]}")
                st["current"] = hits[0]
                st["box"] = ""
        else:
            st["box"] += data.replace(b"\x1b[200~", b"").replace(b"\x1b[201~", b"").decode()
        return {"ok": True, "written": len(data)}

    def read(_sid=None, lines=None, **_k):
        s = screen()
        return "\n".join(s.splitlines()[-lines:]) if lines else s

    actions.forget_machine_typing()
    with mock.patch.object(holo_terminal, "capture", read), \
            mock.patch.object(holo_terminal, "capture_checked", read), \
            mock.patch.object(holo_terminal, "list_panes",
                              lambda: [{"pane_id": "s", "command": "antigravity", "alive": True}]), \
            mock.patch.object(holo_terminal, "_state_capture_lines", lambda _p: 40), \
            mock.patch.object(actions.ptyd_client, "input", write), \
            mock.patch.object(panes.time, "sleep", lambda *_a, **_k: None), \
            mock.patch.object(panes.train_store, "read_agent_config", lambda: cal), \
            mock.patch.object(actions, "_emit_popup_event", lambda **_k: None):
        r = panes._agy_select_model("s", model, effort)
    keys = [k if k in (b"\x15", b"\r") else k.replace(b"\x1b[200~", b"")
            .replace(b"\x1b[201~", b"").decode() for k in st["keys"]]
    return r, keys, st["box"]


def test_a_model_below_orchestrator_is_one_command_and_one_enter():
    r, keys, box = _run("Gemini 3.8 Flash", "low")
    assert r == {"ok": True, "moves": 0, "set": "Gemini 3.8 Flash (Low)"}, r
    assert keys == [b"\x15", "/model Gemini 3.8 Flash (Low)", b"\r"] and box == ""


def test_auto_effort_names_the_row_from_the_calibration():
    r, keys, _box = _run("Gemini 4 Neon", None)
    assert r["ok"] and r["set"] == "Gemini 4 Neon (High)", r
    assert keys == [b"\x15", "/model Gemini 4 Neon (High)", b"\r"]


def test_a_stale_calibration_clears_its_own_line_and_never_enters():
    cal = {"agents": {"antigravity": {"efforts_by_model": {"Gemini 3.8 Flash": ["xhigh"]}}}}
    r, keys, box = _run("Gemini 3.8 Flash", "xhigh", cal=cal)
    assert r["ok"] is False and "does not light" in r["error"], r
    assert b"\r" not in keys and keys[-1] == b"\x15" and box == ""


def test_rows_near_a_stale_name_never_get_an_enter_and_the_hold_says_clear():
    cal = {"agents": {"antigravity": {"efforts_by_model": {"Gemini 3.8 Flash": ["xhigh"]}}}}
    r, keys, box = _run("Gemini 3.8 Flash", "xhigh", cal=cal, near=True)
    assert b"\r" not in keys, keys
    assert r["ok"] is False
    if r.get("stalled"):                      # the guard refused the Ctrl-U: say "clear", not Enter
        assert r.get("clear_only") is True and "never Enter" in r["error"]
        assert box == "/model Gemini 3.8 Flash (XHigh)"
    else:
        assert box == ""


def test_the_clear_hold_never_says_press_enter():
    how = panes.not_delivered_remedy("c", "CO", {"state": "clear", "why": "lit another row"},
                                     kind="setup")
    assert "Ctrl-U" in how and "never press Enter" in how


class TestArgumentCompletionShapes:
    """Audit 2026-11-29, finding 5: only agy-shaped completion rows are the box's own."""

    @staticmethod
    def _screen(box, rows, foot=("  ↑/↓ Navigate · enter Select · tab Complete",)):
        return "\n".join(["─" * 60, "> " + box, "─" * 60, *rows, *foot])

    @pytest.mark.parametrize("box,rows", [
        ("/model Switch and clear context?", ["> Switch and clear context?     y/n"]),
        ("/model Delete all sessions?", ["> Delete all sessions?   yes"]),
        ("/model 1. Delete everything", ["> 1. Delete everything   now"]),
        ("/model Switch anyway", ["> Switch anyway   confirm"]),
    ])
    def test_a_question_or_numbered_row_is_never_the_boxs_own(self, box, rows):
        v = popups.detect(self._screen(box, rows), "antigravity")
        assert not popups.owns_draft(v, [box]), v.as_dict()

    def test_a_row_of_buttons_is_no_status_line(self):
        box = "/model Gemini 4 Neon (Low)"
        rows = ["> Gemini 4 Neon (Low)         gemini-4-neon-low"]
        ok = self._screen(box, rows, ("  ↑/↓ Navigate · enter Select · tab Complete",
                                      " " * 70 + "accept-edits · Orchestrator (Argon)"))
        assert popups.owns_draft(popups.detect(ok, "antigravity"), [box])
        bad = self._screen(box, rows, ("  ↑/↓ Navigate · enter Select · tab Complete",
                                       " " * 70 + "Allow once · Allow always · Deny"))
        assert not popups.owns_draft(popups.detect(bad, "antigravity"), [box])

    def test_the_bare_command_branch_takes_no_status_only_line(self):
        screen = "\n".join(["─" * 60, "> /model", "─" * 60, "> /model  Set a model",
                            "  ↑/↓ Navigate · enter Select · tab Complete",
                            " " * 70 + "auto · Gemini 4 Neon · low"])
        assert not popups.owns_draft(popups.detect(screen, "antigravity"), ["/model"])


def test_a_model_that_is_already_set_is_confirmed_too():
    """Run 2026-11-29_0002: the AU pane answered "Model already set to Gemini 3.8 Flash (Low)"
    (agy keeps the model the CO pane set for all its panes) and the setup was held for nothing."""
    r, keys, _box = _run("Gemini 3.8 Flash", "low", current="Gemini 3.8 Flash (Low)")
    assert r["ok"] and r["set"] == "Gemini 3.8 Flash (Low)", r
    assert keys == [b"\x15", "/model Gemini 3.8 Flash (Low)", b"\r"]

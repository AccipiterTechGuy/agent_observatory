"""Server-side regressions for the /talk fixes (observatory_bug_report talk lane):
TALK-06 (a reply's turn), TALK-09 (persona save), TALK-10 (enumeration_ok). The page-side fixes
(TALK-02/03/04/05/07/08 and the client half of 06/10) are browser-checked."""
from __future__ import annotations

import asyncio
import importlib
import json
import re
from types import SimpleNamespace

import httpx
import pytest

from api import pane_live as pl
from observatory import holo_terminal


def _req(method, path, **kw):
    app = importlib.import_module("app").app

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as c:
            return await c.request(method, path, **kw)
    return asyncio.run(go())


# ---- TALK-06: the same reply text on a later turn carries a higher turn
@pytest.fixture()
def reply_env(monkeypatch):
    conv = {"lines": [], "turns": []}
    monkeypatch.setattr(pl.holo_terminal, "pane_pid", lambda addr: 1234)
    monkeypatch.setattr(pl.transcript_mod, "agent_process_for", lambda addr, pid: (pid, "claude"))
    monkeypatch.setattr(pl.holo_terminal, "list_panes",
                        lambda: [{"pane_id": "p1", "addr": "p1", "command": "claude"}])
    monkeypatch.setattr(pl, "_convo_from_history", lambda addr: list(conv["lines"]))
    monkeypatch.setattr(pl, "_convo_from_history_with_turns",
                        lambda addr, **k: (list(conv["lines"]), list(conv["turns"])))
    monkeypatch.setattr(pl.holo_terminal, "capture", lambda *a, **k: "")
    monkeypatch.setattr(pl.holo_terminal, "_processing_re_for", lambda addr: re.compile(r"(?!x)x"))
    return conv


def _latest():
    return json.loads(asyncio.run(pl.api_session_log_latest_reply("p1")).body)


def test_identical_reply_on_the_next_turn_has_a_new_turn(reply_env):
    U, A = pl._USER_MARK, pl._ASST_MARK
    reply_env["lines"] = [U, "ping?", A, "pong"]
    reply_env["turns"] = [{"role": "user", "ts": "10:00:01", "input_seq": 7},
                          {"role": "assistant", "ts": "10:00:03"}]
    first = _latest()
    reply_env["lines"] = [U, "ping?", A, "pong", U, "ping again?", A, "pong"]
    reply_env["turns"] += [{"role": "user", "ts": "10:00:09", "input_seq": 8},
                           {"role": "assistant", "ts": "10:00:11"}]
    second = _latest()
    assert first["text"] == second["text"] == "pong"
    assert first["hash"] == second["hash"]          # the hash stays text-only (source-stable)
    assert first["turn"] != second["turn"]


def test_turn_still_moves_when_the_window_count_is_flat(reply_env):
    """Past the 5000-line window the number of user lines stays flat (audit): the identity comes
    from the newest user turn's stamp, so it still changes."""
    U, A = pl._USER_MARK, pl._ASST_MARK
    reply_env["lines"] = [U, "q", A, "ok"] * 3
    reply_env["turns"] = [{"role": "user", "ts": "t1", "input_seq": 1}, {"role": "assistant", "ts": "t1b"}]
    a = _latest()
    reply_env["turns"] = reply_env["turns"][1:] + [{"role": "user", "ts": "t2", "input_seq": 2},
                                                   {"role": "assistant", "ts": "t2b"}]
    b = _latest()
    assert a["hash"] == b["hash"] and a["turn"] != b["turn"]


def test_turn_is_stable_across_polls_of_the_same_reply(reply_env):
    U, A = pl._USER_MARK, pl._ASST_MARK
    reply_env["lines"] = [U, "q", A, "ok"]
    reply_env["turns"] = [{"role": "user", "ts": "t1", "input_seq": 1}, {"role": "assistant", "ts": "t1b"}]
    assert _latest()["turn"] == _latest()["turn"]


# ---- TALK-09: a lone surrogate never empties the saved persona
def test_a_lone_surrogate_is_refused_and_keeps_the_saved_persona(tmp_path, monkeypatch):
    from Local_AI_Chat import persona
    override = tmp_path / "system_prompt.local.md"
    monkeypatch.setattr(persona, "OVERRIDE_PATH", override)
    assert _req("PUT", "/api/holy/system-prompt", json={"text": "persona v1"}).status_code == 200
    r = _req("PUT", "/api/holy/system-prompt", content='{"text": "bad \\ud800 char"}',
             headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and "surrogate" in r.json()["error"]
    assert override.read_text(encoding="utf-8") == "persona v1\n"
    assert not list(tmp_path.glob(".system_prompt.*"))       # no temp file left behind


# ---- TALK-10: a failed / untrusted enumeration is flagged, not passed off as "no panes"
@pytest.fixture()
def term_env(monkeypatch):
    monkeypatch.setattr(pl.loop_engine_settings, "load_config", lambda: SimpleNamespace(enabled=False))
    monkeypatch.setattr(pl, "_board", SimpleNamespace(units={}))


def _terminals():
    return json.loads(asyncio.run(pl.api_terminals()).body)


def test_enumeration_ok_true_for_a_real_empty_list(term_env, monkeypatch):
    monkeypatch.setattr(pl.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([], enumeration_ok=True))
    d = _terminals()
    assert d["terminals"] == [] and d["enumeration_ok"] is True


def test_enumeration_ok_false_when_ptyd_listing_is_untrusted(term_env, monkeypatch):
    monkeypatch.setattr(pl.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([], enumeration_ok=False))
    assert _terminals()["enumeration_ok"] is False


def test_enumeration_ok_false_when_the_listing_raises(term_env, monkeypatch):
    def boom():
        raise RuntimeError("ptyd down")
    monkeypatch.setattr(pl.holo_terminal, "list_panes_rich", boom)
    d = _terminals()
    assert d["terminals"] == [] and d["enumeration_ok"] is False

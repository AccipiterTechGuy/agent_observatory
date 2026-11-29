"""talk-voice-live-pipeline-repair (2026-10-20): /talk's reply for a bound codex pane comes from the
rollout's own records — the turn's `final_answer`, never a commentary note, a stale stored turn or
a screen parse — and codex's memory-citation XML never reaches the panel or the voice.

The record sequences below are the SHAPES measured in the operator's live rollout (codex 0.163.0,
session 01a157cf…) for the three turns that were spoken wrong on 2026-10-20: a commentary note
then a final answer (09:01), several notes around tool calls (09:02), and a no-tool reply (09:33).
"""
from __future__ import annotations

import asyncio
import json

import app
from api import pane_live as pane_live_mod
from chat_history import provider_reply, store, vendor_codex
from chat_history.adapters.codex import latest_turn_reply_codex
from observatory import holo_terminal
from observatory import transcript as transcript_mod

CITATION = ("<oai-mem-citation>\n<citation_entries>\n"
            "MEMORY.md:410-410|note=[Used end-to-end voice verification guidance]\n"
            "</citation_entries>\n<rollout_ids>\n01a14f33-bc85-7b01-899b-74fc02644f17\n"
            "</rollout_ids>\n</oai-mem-citation>")


def _ts(sec):
    return f"2026-10-20T06:01:{sec:06.3f}Z"


def _user(text, sec, mid="msg_u"):
    return {"timestamp": _ts(sec), "type": "response_item",
            "payload": {"type": "message", "role": "user", "id": mid,
                        "content": [{"type": "input_text", "text": text}]}}


def _asst(text, sec, phase=None, mid="msg_a"):
    payload = {"type": "message", "role": "assistant", "id": mid,
               "content": [{"type": "output_text", "text": text}]}
    if phase:
        payload["phase"] = phase
    return {"timestamp": _ts(sec), "type": "response_item", "payload": payload}


def _event(kind, sec):
    return {"timestamp": _ts(sec), "type": "event_msg", "payload": {"type": kind}}


def _tool(sec):
    return {"timestamp": _ts(sec), "type": "response_item",
            "payload": {"type": "custom_tool_call", "name": "exec", "input": "ls"}}


PREVIOUS = [_user("Fifteen seconds test", 1.0, "msg_u0"),
            _asst("Older final answer.", 2.0, "final_answer", "msg_a0"),
            _event("task_complete", 2.1)]


# ------------------------------------------------------------------ record selection (pure)
def test_commentary_is_progress_until_the_final_answer_lands():
    recs = PREVIOUS + [
        _user("Yeah we can test and check if it works now.", 7.4, "msg_u1"),
        _asst("I'll watch the live speech log for this test.", 10.6, "commentary", "msg_c1"),
        _tool(11.0)]
    r = latest_turn_reply_codex(recs)
    # the 09:01:34.814 failure: this note was spoken and consumed the turn
    assert r["text"] == "" and r["phase"] == "" and not r["ended"]
    assert r["progress"] == "I'll watch the live speech log for this test."
    assert r["prompt"] == "Yeah we can test and check if it works now."
    assert r["prompt_id"] == "msg_u1"
    final = "Your message came through correctly.\n\nDoes the voice start faster now?"
    r = latest_turn_reply_codex(recs + [_asst(final + "\n\n" + CITATION, 34.6, "final_answer", "msg_f1")])
    # available the moment codex writes it — task_complete is not required for a tagged final
    assert r["text"] == final and r["phase"] == "final_answer" and r["reply_id"] == "msg_f1"
    assert r["progress"] == "" and "oai-mem-citation" not in r["text"]
    assert abs(r["reply_at"] - r["prompt_at"] - 27.2) < 1e-6


def test_several_notes_around_tools_never_stitch_into_the_reply():
    recs = PREVIOUS + [
        _user("For me like around fifteen seconds", 7.9, "msg_u2"),
        _asst("Fifteen seconds is still too long.", 13.5, "commentary", "msg_c1"), _tool(14),
        _asst("The live log confirms the new code is loaded.", 45.2, "commentary", "msg_c2"), _tool(46),
        _asst("We'll leave Observatory running.\n\n" + CITATION, 47.8, "final_answer", "msg_f2"),
        _event("task_complete", 47.9)]
    r = latest_turn_reply_codex(recs)
    assert r["text"] == "We'll leave Observatory running."
    assert "Fifteen seconds" not in r["text"] and "live log" not in r["text"]


def test_no_reply_yet_never_falls_back_to_the_previous_turn():
    # the 09:33 shape: the new prompt is recorded, its answer is not — the PREVIOUS turn's final
    # (or any screen text) must not stand in for it
    r = latest_turn_reply_codex(PREVIOUS + [_user("Testing test reply something, okay.", 57.2, "msg_u3")])
    assert r["prompt"] == "Testing test reply something, okay."
    assert r["text"] == "" and r["progress"] == "" and not r["ended"]
    r = latest_turn_reply_codex(PREVIOUS + [
        _user("Testing test reply something, okay.", 57.2, "msg_u3"),
        _asst("Test received. This is the quick voice reply.", 63.5, "final_answer", "msg_f3")])
    assert r["text"] == "Test received. This is the quick voice reply."


def test_untagged_rollout_answers_with_the_last_message_once_the_turn_ends():
    recs = [_user("hi", 1.0), _asst("Checking the logs.", 2.0), _tool(3), _asst("All good.", 4.0)]
    r = latest_turn_reply_codex(recs)
    assert r["text"] == "" and r["progress"] == "All good."      # not ended: still progress
    r = latest_turn_reply_codex(recs + [_event("task_complete", 4.1)])
    assert r["text"] == "All good." and r["phase"] == "last_message" and r["progress"] == ""


def test_an_aborted_turn_has_no_reply():
    recs = [_user("hi", 1.0), _asst("Starting.", 2.0, "commentary"), _event("turn_aborted", 3.0)]
    r = latest_turn_reply_codex(recs)
    assert r["ended"] and r["aborted"] and r["text"] == ""


def test_injections_do_not_open_a_turn():
    recs = [_user("real question", 1.0, "msg_real"), _asst("Answer.", 2.0, "final_answer"),
            _user("<environment_context>\n<cwd>/x</cwd>\n</environment_context>", 3.0, "msg_inj")]
    r = latest_turn_reply_codex(recs)
    assert r["prompt_id"] == "msg_real" and r["text"] == "Answer."
    assert latest_turn_reply_codex([_asst("orphan", 1.0, "final_answer")]) is None


# ------------------------------------------------------------------ citation hygiene
def test_memory_citation_block_is_removed_but_prose_about_it_is_kept():
    assert vendor_codex.strip_memory_citations("Done.\n\n" + CITATION) == "Done."
    prose = "The reply leaked raw `<oai-mem-citation>` XML and a `</oai-mem-citation>` close tag."
    assert vendor_codex.strip_memory_citations(prose) == prose
    unclosed = "Done.\n<oai-mem-citation>\n<citation_entries>\nMEMORY.md:1"
    assert vendor_codex.strip_memory_citations(unclosed) == unclosed


def test_conversation_markers_strip_citations_only_from_provider_codex_sections():
    body = "Answer text.\n\n" + CITATION
    lines, _ = store._markers_from_turns_detail([
        {"role": "user", "text": "q", "when": "t1", "source": "observatory_sendbox", "input_seq": 1},
        {"role": "assistant", "text": body, "when": "t2", "source": "provider_codex", "input_seq": 1},
    ])
    assert "Answer text." in lines and not any("oai-mem-citation" in ln for ln in lines)
    assert not any("rollout_ids" in ln or "MEMORY.md" in ln for ln in lines)
    # a screen-swept / other-provider section is not codex's wire: its text is left as written
    lines, _ = store._markers_from_turns_detail([
        {"role": "assistant", "text": body, "when": "t2", "source": "", "input_seq": None}])
    assert any("oai-mem-citation" in ln for ln in lines)


# ------------------------------------------------------------------ the file-tail reader
def _write(path, recs, tail=b""):
    with open(path, "wb") as fh:
        for rec in recs:
            fh.write(json.dumps(rec).encode() + b"\n")
        fh.write(tail)


def test_tail_reader_ignores_a_torn_line_and_caches_by_stat(tmp_path):
    path = str(tmp_path / "rollout.jsonl")
    _write(path, PREVIOUS + [_user("new q", 5.0, "msg_n")], tail=b'{"timestamp": "2026-10-20T06:01')
    r = provider_reply.latest_codex_reply(path)
    assert r["prompt"] == "new q" and r["text"] == ""
    assert provider_reply.latest_codex_reply(path) is r          # unchanged stat -> cached object
    _write(path, PREVIOUS + [_user("new q", 5.0, "msg_n"), _asst("New final.", 6.0, "final_answer")])
    assert provider_reply.latest_codex_reply(path)["text"] == "New final."


def test_tail_reader_grows_past_a_large_tool_output(tmp_path, monkeypatch):
    monkeypatch.setattr(provider_reply, "_TAIL_BYTES", 4096)
    big = {"timestamp": _ts(6), "type": "response_item",
           "payload": {"type": "custom_tool_call_output", "output": "x" * 50_000}}
    path = str(tmp_path / "rollout.jsonl")
    _write(path, PREVIOUS + [_user("long tool turn", 5.0, "msg_l"), big, big,
                             _asst("Done after tools.", 9.0, "final_answer")])
    r = provider_reply.latest_codex_reply(path)
    assert r["prompt"] == "long tool turn" and r["text"] == "Done after tools."
    # appended records re-read from the prompt's line (the anchor), not a regrown window
    with open(path, "ab") as fh:
        fh.write(json.dumps(_user("next", 10.0, "msg_next")).encode() + b"\n")
    assert provider_reply.latest_codex_reply(path)["prompt"] == "next"


def test_pane_reply_modes(monkeypatch, tmp_path):
    path = str(tmp_path / "rollout.jsonl")
    _write(path, PREVIOUS)
    rows = {"bound": {"effective_source": "provider", "cli": "codex", "transcript_path": path},
            "unbound": {"effective_source": "provider", "cli": "codex", "transcript_path": ""},
            "stopped": {"effective_source": "provider", "cli": "codex", "transcript_path": path,
                        "health": {"stopped": True}},
            "claude": {"effective_source": "provider", "cli": "claude", "transcript_path": path},
            "fallback": {"effective_source": "screen", "cli": "codex", "transcript_path": path}}
    monkeypatch.setattr(provider_reply, "_registry_record", lambda pid: rows.get(pid))
    assert provider_reply.pane_reply("bound")["reply"]["text"] == "Older final answer."
    assert provider_reply.pane_reply("unbound")["mode"] == "pending"
    assert provider_reply.pane_reply("stopped")["mode"] == "pending"
    assert provider_reply.pane_reply("claude")["mode"] == "pending"
    assert provider_reply.pane_reply("fallback")["mode"] == "screen"
    assert provider_reply.pane_reply("nobody")["mode"] == "screen"


def test_unbound_codex_pane_reads_the_rollout_its_process_holds(monkeypatch, tmp_path):
    # AU pass 1: a fresh pane's first final was written 4 s before the coordinator persisted the
    # binding, and the reply door had nothing to read until then (final -> audible 5.3 s). The
    # coordinator's own fd discovery names the rollout at once; only its "fd" verdict counts, and
    # nothing is written (the registry row is untouched — the coordinator still binds).
    from chat_history.adapters import codex as codex_adapter
    path = str(tmp_path / "rollout.jsonl")
    _write(path, PREVIOUS)
    row = {"effective_source": "provider", "cli": "codex", "transcript_path": "",
           "binding_pending_reason": "binding_pending:binding_awaiting_first_accepted_turn"}
    before = dict(row)
    monkeypatch.setattr(provider_reply, "_registry_record", lambda pid: row)
    monkeypatch.setattr(provider_reply, "_DISCOVERED", {})
    calls = []

    def discover(pane, record, *, age_s, timeout_s):
        calls.append((pane, age_s, timeout_s))
        return verdict["v"]
    monkeypatch.setattr(codex_adapter, "discover_codex_binding", discover)
    verdict = {"v": {"bind": {"transcript_path": path, "session_uuid": "s1", "via": "fd"}}}
    got = provider_reply.pane_reply("fresh", 4321)
    assert got["mode"] == "codex" and got["bound_via"] == "fd_discovery"
    assert got["reply"]["text"] == "Older final answer." and got["session_uuid"] == "s1"
    assert calls[0][0] == {"pane_id": "fresh", "pid": 4321} and calls[0][2] == float("inf"), \
        "never past the bind timeout: no ledger fallback verdict"
    assert row == before, "read-only: the registry row is not touched"
    provider_reply.pane_reply("fresh", 4321)
    assert len(calls) == 1, "cached for the TTL"
    # a ledger-assisted / ambiguous verdict, a wait, or no pid -> still pending (stored chat, no screen)
    for v in ({"bind": {"transcript_path": path, "session_uuid": "s1", "via": "fd+ledger"}},
              {"wait": "rollout_not_written_yet"}, {"fallback": "fd_discovery_conflict:x"}):
        monkeypatch.setattr(provider_reply, "_DISCOVERED", {})
        verdict["v"] = v
        assert provider_reply.pane_reply("fresh", 4321)["mode"] == "pending"
    monkeypatch.setattr(provider_reply, "_DISCOVERED", {})
    assert provider_reply.pane_reply("fresh", None)["mode"] == "pending"


# ------------------------------------------------------------------ the endpoint
def _call(addr):
    return json.loads(asyncio.run(app.api_session_log_latest_reply(addr)).body)


def _patch(monkeypatch, *, prov, convo=(), screen="", visible=""):
    monkeypatch.setattr(provider_reply, "pane_reply", lambda a, pid=None: prov)
    monkeypatch.setattr(pane_live_mod, "_convo_from_history", lambda a: list(convo))
    calls = []

    def capture(*a, **k):
        calls.append(k)
        return visible if "lines" in k else screen
    monkeypatch.setattr(holo_terminal, "capture", capture)
    monkeypatch.setattr(holo_terminal, "pane_pid", lambda *a, **k: 4321)
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [])
    monkeypatch.setattr(transcript_mod, "_agent_process", lambda pid: (4321, "codex"))
    return calls


def test_endpoint_serves_the_codex_final_answer_from_records(monkeypatch):
    rec = latest_turn_reply_codex(PREVIOUS + [
        _user("Testing test reply something, okay.", 57.2, "msg_u3"),
        _asst("Test received. This is the quick voice reply.\n\n" + CITATION, 63.5, "final_answer", "msg_f3")])
    # the stored chat still stitches the previous turn and the terminal looks busy: neither matters
    calls = _patch(monkeypatch, prov={"mode": "codex", "reply": rec},
                   convo=["❯ user", "older", "● assistant", "Fifteen seconds is still too long."],
                   visible="Working (3s • esc to interrupt)")
    d = _call("p")
    assert d["text"] == "Test received. This is the quick voice reply."
    assert d["role"] == "assistant" and d["complete"] is True and d["final"] is True
    assert d["turn"] == "codex:msg_u3" and d["prompt"] == "Testing test reply something, okay."
    assert d["reply_source"] == "provider_record" and d["hash"]
    assert calls == [], "a provider final answer needs no screen capture at all"


def test_endpoint_working_codex_turn_shows_progress_and_is_not_complete(monkeypatch):
    rec = latest_turn_reply_codex(PREVIOUS + [
        _user("Yeah we can test", 7.4, "msg_u1"),
        _asst("I'll watch the live speech log for this test.", 10.6, "commentary")])
    _patch(monkeypatch, prov={"mode": "codex", "reply": rec},
           screen="• Failed (exit 1) /srv/.../.venv/bin/python -m pytest")
    d = _call("p")
    assert d["text"] == "" and d["role"] == "none" and d["complete"] is False
    assert d["progress"] == "I'll watch the live speech log for this test." and not d["final"]


def test_endpoint_provider_pending_pane_never_speaks_a_screen_parse(monkeypatch):
    # the 09:33:04 failure: no stored reply yet + idle terminal -> the screen fallback spoke a
    # previous turn's tool output. A provider-governed pane waits for its records instead.
    calls = _patch(monkeypatch, prov={"mode": "pending", "cli": "codex"},
                   convo=["● assistant", "older", "❯ user", "Testing test reply"],
                   screen="› Testing test reply\n\n• Failed (exit 1) /srv/x/.venv/bin/python\n")
    d = _call("p")
    assert d["role"] == "none" and d["text"] == "" and d["reply_source"] == "stored_chat"
    assert all("lines" in k for k in calls), "no full-screen / scrollback parse for a provider pane"


def test_endpoint_stored_chat_reports_the_latest_user_input_seq(monkeypatch):
    _patch(monkeypatch, prov={"mode": "screen"},
           convo=["❯ user", "q", "● assistant", "answer"])
    monkeypatch.setattr(pane_live_mod, "_convo_from_history_with_turns",
                        lambda a: (["❯ user", "q", "● assistant", "answer"],
                                   [{"i": 0, "role": "user", "ts": "t", "input_seq": 8},
                                    {"i": 2, "role": "assistant", "ts": "t2"}]))
    d = _call("p")
    assert d["text"] == "answer" and d["input_seq"] == 8 and d["turn"] == "t#8"


# ------------------------------------------------------------------ reply catch-up (2026-10-25)
# A provider pane's reply reaches the stored chat only on the 8 s archive sweep, so HologramChat
# voiced a finished claude reply 4-8 s late (measured: written 14:55:22.9, served 14:55:27.5) or
# never, when the operator's next message superseded it first.
def test_endpoint_requests_a_catchup_only_for_an_idle_provider_pane_without_its_reply(monkeypatch):
    from runtime import loops
    asked = []
    monkeypatch.setattr(loops, "request_reply_catchup", lambda a: asked.append(a) or True)
    claude = {"mode": "pending", "cli": "claude"}
    _patch(monkeypatch, prov=claude, convo=["● assistant", "older", "❯ user", "say hi"])
    d = _call("p")
    assert d["role"] == "none" and asked == ["p"], "the GET only asks; it still serves the store"
    asked.clear()
    _patch(monkeypatch, prov=claude, convo=["❯ user", "say hi"],
           visible="✻ Working… (3s · esc to interrupt)")
    monkeypatch.setattr(holo_terminal, "_processing_re_for",
                        lambda a: __import__("re").compile("esc to interrupt"))
    _call("p")
    assert asked == [], "a busy pane has no finished reply to catch up"
    _patch(monkeypatch, prov=claude, convo=["❯ user", "say hi", "● assistant", "hi"])
    _call("p")
    _patch(monkeypatch, prov={"mode": "screen"}, convo=["❯ user", "say hi"])
    _call("p")
    assert asked == [], "a stored reply, or a screen-governed pane, needs no catch-up"


def test_catchup_requests_are_rate_limited_per_pane_and_wake_the_loop():
    from runtime.loops import _ReplyCatchup

    async def run():
        c = _ReplyCatchup()
        assert c.request("p") is False, "nothing is queued before the archiver loop binds"
        c.bind(asyncio.get_running_loop())
        assert c.request("p") is True and c.request("p") is False
        assert c.request("q") is True
        assert await c.wait(1.0) is True
        assert c.take() == ["p", "q"] and c.take() == []
        assert await c.wait(0.01) is False
    asyncio.run(run())


def test_catchup_pass_drains_the_ledger_then_ticks_only_the_requested_pane(monkeypatch):
    from chat_history import ledger_consumer, provider_coordinator
    from runtime import loops

    calls = []
    rows = [{"pane_id": "p", "agent_kind": "claude"}, {"pane_id": "q", "agent_kind": "claude"}]
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: rows)
    monkeypatch.setattr(ledger_consumer, "consume_pane",
                        lambda row: calls.append(("consume", row["pane_id"])) or {})
    monkeypatch.setattr(provider_coordinator, "tick_pane",
                        lambda row, ledger_swept=False: calls.append(
                            ("tick", row["pane_id"], ledger_swept)) or {})
    monkeypatch.setattr(loops._reply_catchup, "take", lambda: ["p"])
    loops._reply_catchup_once()
    assert calls == [("consume", "p"), ("tick", "p", True)]


def test_archiver_runs_a_catchup_between_sweeps_without_an_early_sweep(monkeypatch):
    from runtime import loops

    events = []
    monkeypatch.setattr(loops.config, "CHAT_HISTORY_ARCHIVE_INTERVAL_S", 2.0)
    monkeypatch.setattr(loops, "_archive_chat_history_once", lambda: events.append("sweep"))
    monkeypatch.setattr(loops, "_reply_catchup_once", lambda: events.append("catchup"))
    monkeypatch.setattr(loops, "_reply_catchup", loops._ReplyCatchup())

    async def run():
        task = asyncio.create_task(loops._chat_history_archiver_loop())
        await asyncio.sleep(0.05)
        loops._reply_catchup.request("p")
        await asyncio.sleep(0.2)
        assert events == ["catchup"], "the catch-up runs at once and the sweep keeps its cadence"
        await asyncio.sleep(2.0)
        assert events == ["catchup", "sweep"]
        task.cancel()
    asyncio.run(run())


# ------------------------------------------------------------------ claude folded turns (2026-10-25)
# claude 2.1.306 absorbs a message sent mid-turn into the running turn (`queue-operation remove`,
# `reason: absorbed_mid_turn`). The store files the one reply under the turn's FIRST prompt, so
# the absorbed messages trail it with nothing after them and every long voice turn went unspoken.
def _cprompt(text, uid):
    return {"type": "user", "uuid": uid, "message": {"role": "user", "content": text}}


def _cabsorb(text):
    return {"type": "queue-operation", "operation": "remove", "content": text,
            "reason": "absorbed_mid_turn"}


def _cresult():
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}


def _jsonl(tmp_path, records):
    p = tmp_path / "s.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return str(p)


def _cend():
    return {"type": "system", "subtype": "turn_duration"}


def test_latest_turn_counts_only_its_own_absorptions_and_its_close(tmp_path):
    path = _jsonl(tmp_path, [
        _cprompt("first", "u1"), _cabsorb("Okay."), _cend(),   # an EARLIER turn
        _cprompt("There was a lag.", "u2"), _cresult(),
        _cabsorb("Between   I saw\nyour message."), _cresult(),
        {"type": "user", "isMeta": True, "message": {"content": "<system-reminder>"}}])
    assert provider_reply.claude_latest_turn(path) == {
        "absorbed": frozenset({"Between I saw your message."}), "ended": False,
        "wrapper": False}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_cend()) + "\n")
    assert provider_reply.claude_latest_turn(path)["ended"] is True
    assert provider_reply.claude_latest_turn(str(tmp_path / "missing")) is None


def _claude_endpoint(monkeypatch, tmp_path, records, convo, visible=""):
    path = _jsonl(tmp_path, records)
    _patch(monkeypatch, prov={"mode": "pending", "cli": "claude"}, convo=convo, visible=visible)
    monkeypatch.setattr(provider_reply, "_registry_record",
                        lambda pid: {"transcript_path": path})
    from runtime import loops
    monkeypatch.setattr(loops, "request_reply_catchup", lambda a: True)
    return _call("p")


def test_endpoint_serves_the_folded_reply_to_messages_claude_absorbed(monkeypatch, tmp_path):
    convo = ["❯ user", "There was a lag.", "● assistant", "Fixed it.",
             "❯ user", "Between I saw your message.", "❯ user", "Also extend the pause."]
    recs = [_cprompt("There was a lag.", "u2"), _cabsorb("Between I saw your message."),
            _cabsorb("Also extend the pause.")]
    d = _claude_endpoint(monkeypatch, tmp_path, recs, convo)
    assert d["role"] == "none" and d["complete"] is False, "not before claude closes the turn"
    d = _claude_endpoint(monkeypatch, tmp_path, recs + [_cend()], convo)
    assert d["role"] == "assistant" and d["text"] == "Fixed it." and d["complete"] is True


def test_claude_turn_is_complete_on_its_close_record_not_the_footer(monkeypatch, tmp_path):
    # a background task drops `esc to interrupt` from claude's footer mid-turn: the progress note
    # already in the stored chat was spoken as the reply, then the whole reply again
    convo = ["❯ user", "Fix it", "● assistant", "Checking the log first."]
    d = _claude_endpoint(monkeypatch, tmp_path, [_cprompt("Fix it", "u1"), _cresult()], convo,
                         visible="⏵⏵ auto mode on · 1 shell")
    assert d["text"] == "Checking the log first." and d["complete"] is False
    d = _claude_endpoint(monkeypatch, tmp_path, [_cprompt("Fix it", "u1"), _cend()], convo,
                         visible="✻ Working… esc to interrupt")
    assert d["complete"] is True


def test_endpoint_never_serves_an_earlier_reply_to_a_new_unanswered_turn(monkeypatch, tmp_path):
    # one trailing message was absorbed, the newest opened a NEW turn (no reply yet)
    convo = ["❯ user", "There was a lag.", "● assistant", "Fixed it.",
             "❯ user", "Between I saw your message.", "❯ user", "Hello"]
    d = _claude_endpoint(monkeypatch, tmp_path, [
        _cprompt("There was a lag.", "u2"), _cabsorb("Between I saw your message."), _cend(),
        _cprompt("Hello", "u3"), _cend()], convo)
    assert d["role"] == "none" and d["text"] == ""
    # a new "Okay." turn is not answered by an EARLIER turn that absorbed an "Okay."
    convo = ["❯ user", "first", "● assistant", "done", "❯ user", "Okay."]
    d = _claude_endpoint(monkeypatch, tmp_path, [
        _cprompt("first", "u1"), _cabsorb("Okay."), _cend(), _cprompt("Okay.", "u4"),
        _cend()], convo)
    assert d["role"] == "none"


def _cnotify(uid):
    return {"type": "user", "uuid": uid, "origin": {"kind": "task-notification"},
            "message": {"role": "user", "content":
                        "<task-notification>\n<task-id>b1</task-id>\n</task-notification>"}}


def test_a_task_notification_turn_never_serves_the_previous_reply_to_its_absorbed_message(
        monkeypatch, tmp_path):
    """Live 2026-10-25 (claude 2.1.306, heads rework #1): "start bg30.sh, say started" -> turn
    ends; the job's <task-notification> opens a turn by itself and absorbs "my favourite colour
    is teal". Before the coordinator wrote that turn, the stored chat read [msg1, "started",
    msg2] and the fold served "started" as msg2's reply: it was spoken twice, then the real
    reply. The notification turn's own reply is the only answer."""
    recs = [_cprompt("start it, say started", "u1"), _cend(), _cnotify("u2"),
            _cabsorb("my favourite colour is teal"), _cresult(), _cend()]
    assert provider_reply.claude_latest_turn(_jsonl(tmp_path, recs))["wrapper"] is True
    convo = ["❯ user", "start it, say started", "● assistant", "started",
             "❯ user", "my favourite colour is teal"]
    d = _claude_endpoint(monkeypatch, tmp_path, recs, convo)
    assert d["role"] == "none" and d["text"] == "", "never the previous turn's reply"
    # once the coordinator files the notification turn's reply under the absorbed message
    convo += ["● assistant", "Your favourite colour is teal."]
    d = _claude_endpoint(monkeypatch, tmp_path, recs, convo)
    assert d["text"] == "Your favourite colour is teal." and d["complete"] is True

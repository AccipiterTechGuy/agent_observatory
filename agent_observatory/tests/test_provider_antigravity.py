"""The antigravity provider lane — the 2026-08-15 card, over SYNTHETIC transcript_full JSONL.

FIXTURES, NOT REAL FILES. Row shapes follow the measured agy 1.1.12/1.1.13 census
(`vendor_antigravity`'s docstring: the common keys, the two-block USER_INPUT envelope, the
PLANNER_RESPONSE content/tool_calls split, the CHECKPOINT wrapper) but every byte of CONTENT is
invented here — the operator's transcripts stay out of Git history entirely, by standing rule.

WHAT IS DELIBERATELY ABSENT vs codex's lane: the ledger prompt binder. The card's probe order
held at (a): the pane's agy holds `presence/<conversationId>.lock` from the first turn until
exit (measured live, two panes), so binding is deterministic per pane and ambiguity is only
ever a permanent, VISIBLE fallback — never a guess, never newest-wins. The ledger still gates
the WRITER (alignment), exactly as every lane.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from observatory import actions, config
from chat_history import antigravity_hook
from chat_history import provider_adapters as pa
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from chat_history import store

CONV = "a1b2c3d4-0000-4000-8000-0000000000aa"
CONV_B = "b5c6d7e8-0000-4000-8000-0000000000bb"
PANE = "a6y3nf00d154"


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()
    pa._CANARY_PASSED.clear()
    yield d
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()
    pa._CANARY_PASSED.clear()


def _pane(pane_id=PANE, pid=4242):
    # FIXED start stamps: the store's pane identity key reads them, so two calls must yield the
    # same identity (codex's lane learned this the hard way).
    return {"pane_id": pane_id, "addr": pane_id, "pid": pid,
            "process_start_time": 1718524530.0, "created_at": 1718524530.0,
            "runtime": "antigravity", "command": "agy", "cwd": "/tmp/x"}


# --------------------------------------------------------------------- fixture row shapes

def user_input(step, text):
    return {"step_index": step, "source": "USER_EXPLICIT", "type": "USER_INPUT",
            "status": "DONE", "created_at": f"2026-08-15T12:{step % 60:02d}:00Z",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n"
                       f"<ADDITIONAL_METADATA>\nThe current local time is: t.\n"
                       f"</ADDITIONAL_METADATA>"}


def reply(step, text):
    """A content-carrying PLANNER_RESPONSE — the visible reply, Conversation-owned."""
    return {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE",
            "status": "DONE", "created_at": f"2026-08-15T12:{step % 60:02d}:30Z",
            "content": text}


def tool_step(step, name="run_command", command="ls"):
    return {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE",
            "status": "DONE", "created_at": f"2026-08-15T12:{step % 60:02d}:15Z",
            "tool_calls": [{"name": name, "args": {"CommandLine": command}}]}


def run_command(step, output="SECRET-COMMAND-OUTPUT"):
    return {"step_index": step, "source": "MODEL", "type": "RUN_COMMAND", "status": "DONE",
            "exit_code": 0, "created_at": f"2026-08-15T12:{step % 60:02d}:20Z",
            "content": output}


def checkpoint(step, text="{{ CHECKPOINT 0 }}\nThe earlier parts have been truncated."):
    return {"step_index": step, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
            "created_at": f"2026-08-15T12:{step % 60:02d}:40Z", "content": text}


def marker(step):
    return {"step_index": step, "source": "SYSTEM", "type": "CONVERSATION_HISTORY",
            "status": "DONE", "created_at": f"2026-08-15T12:{step % 60:02d}:05Z"}


def write_transcript(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def transcript_path(tmp_path: Path, conv=CONV) -> Path:
    return (tmp_path / ".gemini" / "antigravity-cli" / "brain" / conv
            / ".system_generated" / "logs" / "transcript_full.jsonl")


def bind(tmp_path, pane_id=PANE, conv=CONV, first_reply_written=False) -> Path:
    """A BOUND antigravity provider pane record (post-discovery state)."""
    path = transcript_path(tmp_path, conv)
    psr.record_spawn(pane_id, {
        "cli": "antigravity", "session_uuid": conv, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "hook",
        "cwd": "/tmp/x", "transcript_path": str(path),
        "minted_at": "2026-08-15T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": first_reply_written,
    })
    return path


def bind_pending(pane_id=PANE, *, minted_at="2099-01-01T00:00:00+03:00", token=None) -> str:
    """An UNBOUND antigravity provider pane record (as plan_spawn writes it at spawn — the
    hook token included, since the per-pane ledger path derives from it). Returns the token."""
    token = token or f"tok-{pane_id}"
    psr.record_spawn(pane_id, {
        "cli": "antigravity", "session_uuid": "", "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "pending",
        "cwd": "/tmp/x", "transcript_path": "",
        "minted_at": minted_at,
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": False,
        "hook_token": token,
    })
    return token


def canary_ok(monkeypatch):
    monkeypatch.setattr(antigravity_hook, "run_canary", lambda timeout_s=30.0: (True, "canary_ok"))


def canary_fail(monkeypatch, detail="canary_hook_not_loaded"):
    """The documented SHAPE TRAP: a malformed hook config loads with exit 0 and ZERO hooks —
    the probe cannot list our hook, so the canary fails."""
    monkeypatch.setattr(antigravity_hook, "run_canary", lambda timeout_s=30.0: (False, detail))


def hook_ledger_row(token, conv, *, transcript, ws=("/tmp/x",), epoch=1786800000):
    """Append one SessionStart payload row to the pane's hook ledger, exactly as the installed
    handler appends it: "<epoch>\t<payload json>"."""
    payload = {"artifactDirectoryPath": str(Path(transcript).parent.parent),
               "conversationId": conv, "modelName": "gemini-test",
               "transcriptPath": str(transcript), "workspacePaths": list(ws)}
    path = antigravity_hook.ledger_path_for(token)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"{epoch}\t{json.dumps(payload)}\n")
    return payload


def tick2(panes=None, **kw):
    pc.tick(panes or [_pane()], **kw)
    return pc.tick(panes or [_pane()], **kw)


_SEQ = {"n": 0}


def ledger_user(text, pane_id=PANE, pid=4242, source="observatory_sendbox"):
    """One ledger-owned user turn. ``source`` is the INGRESS DOOR ptyd committed the line
    through — `observatory_sendbox` for the send-box API, `direct_terminal` for keystrokes typed
    straight into the pane. Alignment is blind to it by design (both are durable operator
    input); the card's sequence is driven through BOTH, so the tests below say which door."""
    _SEQ["n"] += 1
    out = store.append_user_message(_pane(pane_id, pid=pid), text,
                                    source=source, input_seq=_SEQ["n"])
    assert out.get("appended") is True, out
    return out


def ptyd_ledger(monkeypatch, *sends, first_at=None, gap=0, first_seq=0):
    """ptyd's COMMITTED INPUT LEDGER for this pane, as `vendor_ingest.ledger_sends` reads it —
    the surface the bind window's clock is measured from. ``sends=()`` is a pane still sitting
    at its composer; ``first_at`` is the epoch of its first committed send. Pass
    ``sends=None`` for "ptyd could not answer", which is a different fact from either — and
    ``gap``/``first_seq`` for a ledger whose head RETENTION DISCARDED, where `first_at` is only
    the first surviving send (`ledger_sends` derives `complete` from exactly those two)."""
    from chat_history import vendor_ingest as vi

    def fake(pane_id):
        if sends and sends[0] is None:
            return None
        return vi.LedgerKey(sends=tuple(sends), first_at=first_at, gap=gap, first_seq=first_seq,
                            complete=not (gap > 0 or first_seq > 1))
    monkeypatch.setattr(vi, "ledger_sends", fake)


def chat_text(chatdir) -> str:
    files = sorted(chatdir.glob("*.md"))
    return files[0].read_text(encoding="utf-8") if files else ""


# ------------------------------------------------------- quoting, both directions at once

def test_quoted_tool_rows_survive_and_real_tool_rows_never_appear(chatdir, tmp_path):
    """(a) prose QUOTING a tool row is kept verbatim; (b) the real tool_calls / RUN_COMMAND /
    CHECKPOINT rows contribute NOTHING — the screen defect, closed by type."""
    quoted = ("The terminal renders that call as a row like\n"
              "● run_command git status\n"
              "— prose here, and my parser must keep it.")
    path = bind(tmp_path)
    ledger_user("explain the screen ambiguity")
    write_transcript(path, [
        user_input(0, "explain the screen ambiguity"),
        marker(1),
        tool_step(2, command="git status"),
        run_command(3),
        checkpoint(4),
        reply(5, quoted),
        reply(6, "Done — that is the whole trick."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "● run_command git status" in text, "quoted prose was eaten — the screen defect, reborn"
    assert "SECRET-COMMAND-OUTPUT" not in text          # the real RUN_COMMAND body
    assert "CHECKPOINT" not in text                     # the compaction wrapper
    assert '"CommandLine"' not in text                  # the real tool_calls payload
    assert "Done — that is the whole trick." in text
    assert text.count("- assistant") == 1, "two content rows of one turn = ONE logical reply"


@pytest.mark.parametrize("prompt", ["what does <USER_REQUEST> mean?",
                                    "Use <USER_REQUEST> and </USER_REQUEST> as prose"])
def test_wrapper_stripping_is_proven_and_a_prose_USER_REQUEST_prompt_still_aligns(
        chatdir, tmp_path, prompt):
    """THE CARD'S ACCEPTANCE: a prompt containing literal `<USER_REQUEST>` text as PROSE must
    not break alignment — the strip keeps the prose bytes, the ledger match is exact, and the
    reply lands. Both directions: the open tag alone, and the open+close pair."""
    path = bind(tmp_path)
    ledger_user(prompt)
    write_transcript(path, [user_input(0, prompt), reply(1, "aligned reply")])
    tick2()
    assert "aligned reply" in chat_text(chatdir), f"alignment broke on prose prompt: {prompt!r}"


# ------------------------------------------------------------------------------ turn grouping

def test_a_multi_row_reply_groups_to_ONE_reply_in_step_order(chatdir, tmp_path):
    """agy narrates between tool calls: one prompt, many content rows, interleaved with
    tool_calls/RUN_COMMAND/CHECKPOINT rows — ONE logical reply, stream order preserved. A
    CHECKPOINT landing with a LOWER step_index (40/174 live files) does not disturb it."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    write_transcript(path, [
        user_input(0, "tell me a story"),
        reply(1, "Part one."),
        tool_step(2, command="cat notes.txt"),
        run_command(3, "notes body"),
        reply(4, "Part two."),
        checkpoint(2, "a late checkpoint, step_index lower than its predecessor"),
        reply(6, "Part three."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "one prompt = ONE logical reply"
    body = text.split("- assistant", 1)[1]
    assert body.index("Part one.") < body.index("Part two.") < body.index("Part three.")
    assert "notes body" not in text and "CHECKPOINT" not in text
    assert "[provider_antigravity#0]" in text, "antigravity's own provenance"


def test_reply_fragments_are_emitted_in_step_index_order_not_file_order(chatdir, tmp_path):
    """THE CARD'S PRESCRIPTION (re-audit finding): fragments of ONE logical reply are emitted
    in step_index order — a PLANNER_RESPONSE landing steps low in the stream (measured live:
    12→10, 34→32) must not scramble the reply. The auditor's REPRO shape, pinned."""
    path = bind(tmp_path)
    ledger_user("order check")
    records = [user_input(0, "order check"),
               reply(2, "second by step"),
               reply(1, "first by step")]
    write_transcript(path, records)
    groups = pa.group_turns_antigravity(records)
    assert groups[0]["texts"] == ["first by step", "second by step"]
    assert groups[0]["uuids"] == ["step:1", "step:2"]
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    body = text.split("- assistant", 1)[1]
    assert body.index("first by step") < body.index("second by step")


def test_content_arriving_before_ANY_prompt_joins_nothing_BUT_IS_COUNTED(chatdir, tmp_path):
    """claude's unknown-parent rule, flattened to 'no open group': a content row with no
    preceding USER_INPUT is left out rather than guessed into a turn — AND SAID OUT LOUD.

    The refusal is right; being unable to say it was this card's drop point. agy's transcript
    can begin mid-stream (measured read-only over the whole live corpus 2026-08-16: 71 such
    rows / 21,125 characters across 8 of 188 conversations), so the census folds them into the
    payload's `reply_unowned:` clause instead of dropping them without a word.
    """
    path = bind(tmp_path)
    ledger_user("the real prompt")
    write_transcript(path, [
        reply(0, "SECRET-ORPHAN-CONTENT"),
        user_input(1, "the real prompt"),
        reply(2, "the real reply"),
    ])
    report = tick2()
    text = chat_text(chatdir)
    assert "the real reply" in text
    assert "SECRET-ORPHAN-CONTENT" not in text
    # THE VISIBLE HALF: the payload names the row and quotes its head, so an operator watching a
    # Conversation with a hole in it can see the hole.
    assert report[PANE]["unowned_replies"] == 1
    reason = report[PANE]["hold_reason"]
    assert reason.startswith("reply_unowned:1 reply record(s) belong to no turn;")
    assert "record=step:0" in reason and "SECRET-ORPHAN-CONTENT" in reason
    assert psr.lookup(PANE)["hold_reason"] == reason
    assert not psr.lookup(PANE)["health"]["stopped"], "a census is not a health stop"


def test_the_unowned_census_stays_RETIRED_on_an_ordinary_conversation(chatdir, tmp_path):
    """A reason that cries wolf is worth no more than the silence it replaced: every row of a
    clean file — tool_calls steps, RUN_COMMAND, CHECKPOINT and multi-fragment replies alike —
    is either owned or not conversation at all, so the clause never appears."""
    path = bind(tmp_path)
    ledger_user("do the thing")
    write_transcript(path, [
        user_input(0, "do the thing"), reply(1, "Starting."), tool_step(2, "ls"),
        run_command(3), checkpoint(4), marker(5), reply(6, "Finished cleanly."),
    ])
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 1
    assert report[PANE]["unowned_replies"] == 0
    assert report[PANE]["hold_reason"] == ""
    assert psr.lookup(PANE).get("hold_reason", "") == ""


def test_the_census_counts_the_orphan_even_when_a_LATER_turn_is_held(chatdir, tmp_path):
    """The two clauses answer two different questions and must not swallow one another: a held
    settled turn is an exchange this tick could not write, an unowned row is prose whose prompt
    the file does not carry at all. Both, in one glance."""
    path = bind(tmp_path)
    write_transcript(path, [
        reply(0, "SECRET-ORPHAN-CONTENT"),
        user_input(1, "a prompt the ledger never sent"),
        reply(2, "SECRET-HELD-REPLY"),
    ])
    report = tick2()
    assert chat_text(chatdir) == ""
    assert report[PANE]["held_for_alignment"] == 1 and report[PANE]["unowned_replies"] == 1
    reason = report[PANE]["hold_reason"]
    assert "reply_held:1 settled turn(s) not written" in reason
    assert "reason=no_ledger_user_turn" in reason
    assert "reply_unowned:1 reply record(s) belong to no turn" in reason
    assert reason.index("reply_held:") < reason.index("reply_unowned:")


def test_repeated_identical_replies_are_BOTH_stored(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("say ok"); ledger_user("say it again")
    write_transcript(path, [
        user_input(0, "say ok"), reply(1, "OK, done."),
        user_input(2, "say it again"), reply(3, "OK, done."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("OK, done.") == 2
    assert text.count("- assistant") == 2
    assert "[provider_antigravity#0]" in text and "[provider_antigravity#1]" in text


def test_restart_reappends_nothing(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one"); ledger_user("two")
    write_transcript(path, [
        user_input(0, "one"), reply(1, "first reply"),
        user_input(2, "two"), reply(3, "second reply"),
    ])
    tick2()
    before = chat_text(chatdir)
    assert before.count("- assistant") == 2
    store._DEDUP_CACHE.clear()               # the restart: all process-local state gone
    pc._FD_REVERIFIED.clear()
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == before, "a restart re-appended provider turns"


# --------------------------------------------------------------------------- the settle rule

def test_tail_waits_while_mid_tool_and_writes_on_quiet_text_end(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("do the thing")
    base = [user_input(0, "do the thing"), reply(1, "Starting."), tool_step(2, "sleep 60")]
    write_transcript(path, base)
    pc.tick([_pane()])
    early = chat_text(chatdir)
    assert early.count("- assistant") == 1 and "Starting." in early, \
        "finished text of an open turn is shown as it lands (tail_streams, 2026-10-02)"
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == early, "idle ticks on an open turn rewrite nothing"
    write_transcript(path, base + [run_command(3, "done"), reply(4, "Finished cleanly.")])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Starting." in text and "Finished cleanly." in text


def test_an_interrupted_tail_still_lands(chatdir, tmp_path):
    """agy writes NO close record for an interrupted turn: the stall release is the only door
    an interrupted reply has, and the partial text is a reply the operator saw."""
    path = bind(tmp_path)
    ledger_user("go")
    write_transcript(path, [user_input(0, "go"),
                            reply(1, "Half an answer, then Esc."), tool_step(2, "sleep 60")])
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    assert "Half an answer, then Esc." in chat_text(chatdir)


def test_a_reply_growing_after_settle_stays_ONE_reply(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("story please")
    first = [user_input(0, "story please"), reply(1, "Chapter one.")]
    write_transcript(path, first)
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1
    write_transcript(path, first + [reply(2, "Chapter two.")])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the grown turn must stay ONE reply"
    assert "Chapter one." in text and "Chapter two." in text


def test_a_late_lower_step_fragment_reorders_the_stored_reply_in_place(chatdir, tmp_path):
    """THE REWORK-2 REPRO, end to end through the real writer: a fragment with a LOWER
    step_index lands after the turn settled. The reply must be rewritten IN PLACE into
    step_index order — ONE logical reply, each fragment exactly once — never a continuation
    duplicate of the old tail with the new fragment dropped."""
    path = bind(tmp_path)
    ledger_user("prompt")
    write_transcript(path, [user_input(0, "prompt"), reply(2, "second")])
    tick2()
    assert "second" in chat_text(chatdir)
    with open(path, "a", encoding="utf-8") as handle:      # the late fragment, appended
        handle.write(json.dumps(reply(1, "first")) + "\n")
    tick2()
    text = chat_text(chatdir)
    assert text.count("[provider_antigravity#0]") == 1, "ONE logical reply, one section"
    assert text.count("first") == 1, "the late fragment was dropped"
    assert text.count("second") == 1, "the stored tail was duplicated (the auditor's REPRO)"
    body = text.split("[provider_antigravity#0]", 1)[1]
    assert body.index("first") < body.index("second"), "step_index order, not arrival order"


def test_the_rewrite_branch_never_rewrites_a_different_turn_under_one_marker(chatdir, tmp_path):
    """The rewrite door's guard, pinned at the door: the marker alone is NOT enough — the
    sidecar's credited uuids must be a SUBSET of this write's (growth). A write under the same
    marker carrying different identities never rewrites the section; uuid-superset growth is
    the only thing that does."""
    negative = _pane("negA00a6y109", pid=909)
    out = store.append_provider_assistant_message(
        negative, "second", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:2"])
    assert out["appended"] is True
    result = store.extend_provider_assistant_message(
        negative, "COMPLETELY DIFFERENT TEXT", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:9"], previous_len=6)
    assert result.get("mode") != "rewrite", "a different identity set must not rewrite"
    neg_text = [f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")
                if "second" in f.read_text(encoding="utf-8")]
    assert neg_text and "second" in neg_text[0], "the original turn survived"

    positive = _pane("posB00a6y110", pid=910)
    out = store.append_provider_assistant_message(
        positive, "second", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:2"])
    assert out["appended"] is True
    result2 = store.extend_provider_assistant_message(
        positive, "first\n\nsecond", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=6)
    assert result2.get("mode") == "rewrite", "uuid-superset growth DID rewrite — and didn't"
    pos_text = [f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")
                if "first" in f.read_text(encoding="utf-8")]
    assert pos_text and pos_text[0].count("second") == 1 and pos_text[0].count("first") == 1


def test_a_replayed_completed_rewrite_is_unchanged_never_a_continuation(chatdir, tmp_path):
    """THE REWORK-3 REPRO (auditor, verbatim): crash after the durable rewrite but before the
    coordinator's cursor save replays the IDENTICAL extend with a stale previous_len. It must
    skip 'unchanged' — restart re-appends nothing, the card's own contract."""
    pane = _pane("replay0a6y111", pid=911)
    out = store.append_provider_assistant_message(
        pane, "second", provider="provider_antigravity", turn_seq=0, record_uuids=["step:2"])
    assert out["appended"] is True
    first = store.extend_provider_assistant_message(
        pane, "first\n\nsecond", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=6)
    assert first.get("mode") == "rewrite"
    replay = store.extend_provider_assistant_message(
        pane, "first\n\nsecond", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=6)
    assert replay.get("skipped") == "unchanged" and not replay.get("appended"), replay
    text = [f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")][0]
    assert text.count("[provider_antigravity#0]") == 1, "ONE section — the replay appended a tail"
    assert text.count("first") == 1 and text.count("second") == 1


def test_a_replayed_completed_REPLACE_is_unchanged_too(chatdir, tmp_path):
    """The same crash window above the ordinary growth path: a replayed completed replace must
    also skip, not append the new tail as a continuation (the replay guard covers both doors)."""
    pane = _pane("replay0a6y112", pid=912)
    out = store.append_provider_assistant_message(
        pane, "Chapter one.", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1"])
    assert out["appended"] is True
    grown = store.extend_provider_assistant_message(
        pane, "Chapter one.\n\nChapter two.", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=12)
    assert grown.get("mode") == "replace"
    replay = store.extend_provider_assistant_message(
        pane, "Chapter one.\n\nChapter two.", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=12)
    assert replay.get("skipped") == "unchanged" and not replay.get("appended"), replay
    text = [f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")][0]
    assert text.count("[provider_antigravity#0]") == 1
    assert text.count("Chapter two.") == 1


def test_a_replayed_completed_CONTINUATION_is_unchanged_never_rewritten(chatdir, tmp_path):
    """THE REWORK-4 REPRO (auditor, verbatim): turn 0 grows AFTER turn 1 landed, so its growth
    is a continuation section (its own section is no longer last). Replaying that completed
    extend with a stale cursor must skip 'unchanged' on IDENTITY — the continuation's body is
    only part of the candidate, so a text guard cannot see it — never rewrite the remainder to
    the full candidate and duplicate the original."""
    pane = _pane("replay0a6y113", pid=913)
    out = store.append_provider_assistant_message(
        pane, "prefix", provider="provider_antigravity", turn_seq=0, record_uuids=["step:1"])
    assert out["appended"] is True
    out = store.append_provider_assistant_message(
        pane, "later turn", provider="provider_antigravity", turn_seq=1, record_uuids=["step:9"])
    assert out["appended"] is True
    first = store.extend_provider_assistant_message(
        pane, "prefix\n\nplus extension", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=6)
    assert first.get("mode") == "continuation", first
    replay = store.extend_provider_assistant_message(
        pane, "prefix\n\nplus extension", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=6)
    assert replay.get("skipped") == "unchanged" and not replay.get("appended"), replay
    text = [f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")][0]
    assert text.count("[provider_antigravity#0]") == 2, "the original plus its one continuation"
    assert text.count("prefix") == 1, "the replay rewrote the remainder to the full candidate"
    assert text.count("plus extension") == 1


def test_a_continuation_crash_before_the_sidecar_save_replays_unchanged(chatdir, tmp_path,
                                                                       monkeypatch):
    """THE REWORK-5 REPRO (auditor, verbatim): a crash AFTER the continuation section is
    durable but BEFORE the sidecar saves its new uuids leaves the identity guard blind (an
    uncredited uuid is presented) and the text guard blind (the last section holds only the
    remainder) — and the uuid-subset force door rewrote that remainder to the whole candidate
    (prefix twice). The durable .md is the source of truth: the turn's own sections already
    joining to exactly the candidate IS the completed write → the sidecar is healed and the
    replay skipped 'unchanged'. Restart re-appends nothing."""
    pane = _pane("replay0a6y113", pid=913)
    out = store.append_provider_assistant_message(
        pane, "prefix", provider="provider_antigravity", turn_seq=0, record_uuids=["step:1"])
    chat_id = out["chat_id"]
    store.append_provider_assistant_message(
        pane, "later turn", provider="provider_antigravity", turn_seq=1, record_uuids=["step:9"])

    def _boom(_chat_id, _data):
        raise RuntimeError("the crash: continuation durable, sidecar save never happened")

    with monkeypatch.context() as m:
        m.setattr(store, "_save_provider_identity", _boom)
        with pytest.raises(RuntimeError):
            store.extend_provider_assistant_message(
                pane, "prefix\n\nplus extension", provider="provider_antigravity", turn_seq=0,
                record_uuids=["step:1", "step:2"], previous_len=6)
    # The torn state itself: continuation written, step:2 never credited.
    assert "step:2" not in store._load_provider_identity(chat_id)["turns"]["0"]["uuids"]
    store._DEDUP_CACHE.clear()   # the restart: every in-process cache is gone
    replay = store.extend_provider_assistant_message(
        pane, "prefix\n\nplus extension", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=6)
    assert replay.get("skipped") == "unchanged" and not replay.get("appended"), replay
    text = [f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")][0]
    assert text.count("[provider_antigravity#0]") == 2, "the original plus its one continuation"
    assert text.count("prefix") == 1, "the force door rewrote the remainder to the candidate"
    assert text.count("plus extension") == 1
    credited = store._load_provider_identity(chat_id)["turns"]["0"]["uuids"]
    assert set(credited) >= {"step:1", "step:2"}, "the replay healed the stale sidecar"


def test_genuine_growth_after_a_continuation_appends_only_the_new_tail(chatdir, tmp_path):
    """The force door's whole-section rewrite is sound ONLY when the section it replaces IS
    the turn's whole stored text. A turn already continued past a later turn has TWO sections
    under its marker; a genuine new fragment (uuid superset) must append just the new tail as
    another continuation — never rewrite the continuation remainder to the whole candidate."""
    pane = _pane("grow0a6y114d", pid=914)
    store.append_provider_assistant_message(
        pane, "prefix", provider="provider_antigravity", turn_seq=0, record_uuids=["step:1"])
    store.append_provider_assistant_message(
        pane, "later turn", provider="provider_antigravity", turn_seq=1, record_uuids=["step:9"])
    first = store.extend_provider_assistant_message(
        pane, "prefix\n\nplus extension", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=6)
    assert first.get("mode") == "continuation", first
    grown = store.extend_provider_assistant_message(
        pane, "prefix\n\nplus extension\n\nmore", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2", "step:3"],
        previous_len=len("prefix\n\nplus extension"))
    assert grown.get("mode") == "continuation", grown
    text = [f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")][0]
    assert text.count("[provider_antigravity#0]") == 3, "original + two continuations"
    assert text.count("prefix") == 1
    assert text.count("plus extension") == 1
    assert text.count("more") == 1


QUOTED_HEAD = "## 2026-01-01 00:00:00 UTC - assistant [provider_antigravity#99]"
FENCED_BASE = "prefix\n" + QUOTED_HEAD


def test_a_fenced_reply_surviving_the_sidecar_crash_replays_unchanged(chatdir, tmp_path,
                                                                      monkeypatch):
    """THE REWORK-6 REPRO (auditor, verbatim): the reply legitimately CONTAINS a store-shaped
    heading line, which _fence_body escapes on write. Reconstruction compared the raw fenced
    bytes to the unfenced candidate, could never match after the continuation-to-sidecar
    crash, and the restart appended the continuation tail a second time. The logical
    (unfenced) text is what must equal the candidate."""
    pane = _pane("replay0a6y113", pid=913)
    out = store.append_provider_assistant_message(
        pane, FENCED_BASE, provider="provider_antigravity", turn_seq=0, record_uuids=["step:1"])
    chat_id = out["chat_id"]
    store.append_provider_assistant_message(
        pane, "later turn", provider="provider_antigravity", turn_seq=1, record_uuids=["step:9"])

    def _boom(_chat_id, _data):
        raise RuntimeError("the crash: continuation durable, sidecar save never happened")

    with monkeypatch.context() as m:
        m.setattr(store, "_save_provider_identity", _boom)
        with pytest.raises(RuntimeError):
            store.extend_provider_assistant_message(
                pane, FENCED_BASE + "\n\nplus extension", provider="provider_antigravity",
                turn_seq=0, record_uuids=["step:1", "step:2"], previous_len=len(FENCED_BASE))
    store._DEDUP_CACHE.clear()   # the restart: every in-process cache is gone
    replay = store.extend_provider_assistant_message(
        pane, FENCED_BASE + "\n\nplus extension", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=len(FENCED_BASE))
    assert replay.get("skipped") == "unchanged" and not replay.get("appended"), replay
    text = [f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")][0]
    assert text.count("[provider_antigravity#0]") == 2, "the original plus its one continuation"
    assert text.count("plus extension") == 1, "the tail was appended a second time"
    # The fencing contract itself round-trips: stored guarded, read back exactly.
    lines = text.split("\n")
    assert QUOTED_HEAD not in lines, "an unguarded store-shaped line would split a turn"
    assert store._HEADING_GUARD + QUOTED_HEAD in lines
    assert store._assistant_marker_bodies(chat_id, "provider_antigravity", 0)[0] == FENCED_BASE
    credited = store._load_provider_identity(chat_id)["turns"]["0"]["uuids"]
    assert set(credited) >= {"step:1", "step:2"}, "the replay healed the stale sidecar"


def test_a_fenced_completed_rewrite_replays_unchanged_too(chatdir, tmp_path, monkeypatch):
    """The SAME fencing blind spot sat in the same-section crash window: a completed
    whole-section rewrite whose text holds a store-shaped line, crashed before the sidecar
    save. The text guard compares raw fenced bytes and misses; the reconstruction guard —
    unfenced — is what recognises the completed write."""
    pane = _pane("fence0a6y115", pid=915)
    out = store.append_provider_assistant_message(
        pane, FENCED_BASE, provider="provider_antigravity", turn_seq=0, record_uuids=["step:1"])
    chat_id = out["chat_id"]

    def _boom(_chat_id, _data):
        raise RuntimeError("the crash: section rewritten, sidecar save never happened")

    with monkeypatch.context() as m:
        m.setattr(store, "_save_provider_identity", _boom)
        with pytest.raises(RuntimeError):
            store.extend_provider_assistant_message(
                pane, FENCED_BASE + "\n\nplus extension", provider="provider_antigravity",
                turn_seq=0, record_uuids=["step:1", "step:2"], previous_len=len(FENCED_BASE))
    store._DEDUP_CACHE.clear()   # the restart
    replay = store.extend_provider_assistant_message(
        pane, FENCED_BASE + "\n\nplus extension", provider="provider_antigravity", turn_seq=0,
        record_uuids=["step:1", "step:2"], previous_len=len(FENCED_BASE))
    assert replay.get("skipped") == "unchanged" and not replay.get("appended"), replay
    text = [f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")][0]
    assert text.count("[provider_antigravity#0]") == 1, "the turn stays ONE section"
    assert text.count("plus extension") == 1
    credited = store._load_provider_identity(chat_id)["turns"]["0"]["uuids"]
    assert set(credited) >= {"step:1", "step:2"}, "the replay healed the stale sidecar"


def test_a_hook_payload_whose_path_names_another_conversation_is_refused(chatdir, home,
                                                                         monkeypatch):
    """THE REWORK-2 REPRO (auditor): conversationId A with a transcriptPath under brain/B,
    matching workspace, passing canary, no held lock — the two halves are only ever believed
    TOGETHER. A cross-session bind this format's per-row health gate could never catch is
    refused on sight, visibly."""
    token = bind_pending()
    b_path = transcript_path(home, CONV_B)
    write_transcript(b_path, [user_input(0, "hi")])
    hook_ledger_row(token, CONV, transcript=b_path)        # id A, path under brain/B
    canary_ok(monkeypatch)
    monkeypatch.setattr(pa, "antigravity_session_fds", lambda pid: {"lock_ids": []})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "hook_ledger_identity_path_mismatch"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "hook_ledger_identity_path_mismatch"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", "nothing was guessed"


# --------------------------------------------------------------------------- ledger alignment

def test_no_reply_is_written_until_its_ledger_user_turn_exists(chatdir, tmp_path):
    path = bind(tmp_path)
    write_transcript(path, [user_input(0, "the typed prompt"), reply(1, "the reply")])
    report = tick2()
    assert chat_text(chatdir) == "", "an assistant-only Conversation was written"
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("the typed prompt")
    tick2()
    text = chat_text(chatdir)
    assert "the reply" in text
    assert text.index("- user") < text.index("- assistant")


def test_an_unrelated_ledger_turn_authorizes_nothing(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("DIFFERENT ledger prompt")
    write_transcript(path, [user_input(0, "provider prompt"),
                            reply(1, "a reply that must stay held")])
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("provider prompt")
    tick2()
    assert "a reply that must stay held" in chat_text(chatdir)


# ------------------------------------------------------------------ fallback + format health

def test_a_missing_step_index_falls_back_before_first_reply(chatdir, tmp_path):
    """step_index is the ONLY per-record identity this format has (the cursor keys on it):
    a row without it is a format shift, and the lane never guesses past one."""
    path = bind(tmp_path)
    ledger_user("hi")
    bad = reply(1, "MUST-NOT-STORE")
    del bad["step_index"]
    write_transcript(path, [user_input(0, "hi"), bad])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:step_index"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_missing_step_index_health_stops_after_first_reply(chatdir, tmp_path):
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    good = [user_input(0, "one"), reply(1, "kept reply"), user_input(2, "two")]
    write_transcript(path, good)
    tick2()
    assert "kept reply" in chat_text(chatdir)
    drifted = reply(3, "post-drift reply")
    del drifted["step_index"]
    write_transcript(path, good + [drifted])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"] == "required_identifier_missing:step_index"
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    assert "post-drift reply" not in chat_text(chatdir)


def test_unknown_row_types_past_the_threshold_stop_writes(chatdir, tmp_path):
    """A NEW unknown row type over the threshold is a health stop, never a guess (the card):
    agy self-updates — one novel sidecar must not freeze the lane, a format shift must."""
    path = bind(tmp_path, first_reply_written=True)
    records = [user_input(0, "one"), reply(1, "r")]
    records += [{"step_index": 10 + i, "source": "MODEL", "type": f"WORMHOLE_{i}",
                 "status": "DONE", "created_at": "2026-08-15T12:10:00Z"} for i in range(10)]
    write_transcript(path, records)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("unknown_record_types")


def test_a_file_shrinking_under_the_cursor_stops_writes(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one")
    full = [user_input(0, "one"), reply(1, "a perfectly fine reply, long enough to notice"),
            user_input(2, "two")]
    write_transcript(path, full)
    tick2()
    assert "perfectly fine reply" in chat_text(chatdir)
    write_transcript(path, full[:1])
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_shrank_under_cursor" in rec_["health"]["diagnostic"]
    assert "perfectly fine reply" in chat_text(chatdir)


def test_a_malformed_MIDDLE_line_is_a_binding_failure(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("hi")
    good = [user_input(0, "hi"), reply(1, "MUST-NOT-STORE")]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(good[0]) + "\n{bad-json\n" + json.dumps(good[1]) + "\n",
                    encoding="utf-8")
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("malformed_record_line:2")
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_rewrite_of_an_EXCLUDED_record_still_health_stops(chatdir, tmp_path):
    """The consumed-prefix digest covers every consumed BYTE, not only the conversational ones:
    a same-size rewrite of a RUN_COMMAND row (never rendered) is a rewrite, full stop."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    good = [user_input(0, "one"), tool_step(1, "echo AAAA"), run_command(2, "AAAA"),
            reply(3, "kept reply")]
    write_transcript(path, good)
    tick2()
    assert "kept reply" in chat_text(chatdir)
    swapped = [user_input(0, "one"), tool_step(1, "echo BBBB"), run_command(2, "BBBB"),
               reply(3, "kept reply")]
    before = path.read_bytes()
    write_transcript(path, swapped)
    assert len(path.read_bytes()) == len(before), "the test only means anything same-size"
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_rewritten_under_cursor" in rec_["health"]["diagnostic"]


def test_a_content_rewrite_of_a_written_reply_health_stops(chatdir, tmp_path):
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    write_transcript(path, [user_input(0, "one"), reply(1, "the honest reply")])
    tick2()
    assert "the honest reply" in chat_text(chatdir)
    write_transcript(path, [user_input(0, "one"), reply(1, "the DOCTORED reply")])
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_rewritten_under_cursor" in rec_["health"]["diagnostic"]


# ----------------------------------------------------- discovery: the hook channel + canary

@pytest.fixture
def home(tmp_path, monkeypatch):
    """The transcript side of binding corroboration lives under ~/.gemini — point HOME at the
    tmp tree so the payload's transcriptPath, the config install, and the fixture files meet
    (the registry only ever persists the ~-collapsed form)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def test_hook_ledger_binds_the_one_sessionstart_payload_durably(chatdir, home, monkeypatch):
    """THE PRIMARY PATH, the card's (b): the pane's SessionStart hook wrote ONE payload to the
    pane's ledger — its conversationId is the binding, its transcriptPath exists, the canary
    passed, and the lane reads from the next tick."""
    token = bind_pending()
    path = transcript_path(home)
    write_transcript(path, [user_input(0, "hi"), reply(1, "hello there")])
    hook_ledger_row(token, CONV, transcript=path)
    ledger_user("hi")
    canary_ok(monkeypatch)
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "hook"}
    rec_ = psr.lookup(PANE)
    assert rec_["session_uuid"] == CONV
    assert rec_["transcript_path"] == "~/" + path.relative_to(home).as_posix(), (
        "the registry persists the ~-collapsed path, never the username")
    assert rec_["binding"] == "hook" and rec_["bound_at"]
    tick2()                                    # bound lane: read, settle, write
    text = chat_text(chatdir)
    assert "hello there" in text
    assert "[provider_antigravity#0]" in text


def test_hook_ledger_waits_while_empty(chatdir, tmp_path, monkeypatch):
    """A pane before its first turn has an empty ledger (SessionStart fires at the FIRST
    invocation — measured): a real state, not a verdict."""
    bind_pending()
    canary_ok(monkeypatch)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "hook_ledger_empty"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider"
    assert rec_["transcript_path"] == ""


def test_hook_ledger_waits_for_the_transcript_to_appear(chatdir, home, monkeypatch):
    """SessionStart lands at the first invocation and the file follows within seconds
    (measured): the tick that sees the payload FIRST must wait, not bind a path it cannot
    read."""
    token = bind_pending()
    hook_ledger_row(token, CONV, transcript=transcript_path(home))
    canary_ok(monkeypatch)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "transcript_not_written_yet"}
    assert psr.lookup(PANE)["transcript_path"] == "", "nothing was guessed"
    write_transcript(transcript_path(home), [user_input(0, "hi"), reply(1, "now bound")])
    ledger_user("hi")
    assert pc.tick([_pane()])[PANE] == {"bound": "hook"}


def test_a_malformed_hook_config_shape_is_the_canarys_verdict_not_a_bind(chatdir, tmp_path,
                                                                         monkeypatch):
    """THE SHAPE TRAP, the card's defence: a malformed hook config loads with exit 0 and ZERO
    hooks, silently — so the canary (which cannot list our hook) must FAIL, and the pane falls
    back VISIBLY at the timeout instead of binding past a hook that will never fire."""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")     # ancient: past the bind timeout
    canary_fail(monkeypatch, "canary_hook_not_loaded")
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "hook_canary_failed:canary_hook_not_loaded"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "hook_canary_failed:canary_hook_not_loaded"
    assert rec_["requested_source"] == "provider", "the payload says what was asked, got, why"


def test_a_failing_canary_retries_while_the_window_is_open(chatdir, home, monkeypatch):
    """A transient probe failure must not condemn: before the timeout the pane waits and
    re-probes; a later pass binds normally."""
    token = bind_pending()
    path = transcript_path(home)
    write_transcript(path, [user_input(0, "hi"), reply(1, "bound after the retry")])
    hook_ledger_row(token, CONV, transcript=path)
    ledger_user("hi")
    canary_fail(monkeypatch, "canary_probe_timeout")
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "hook_canary_pending:canary_probe_timeout"}
    assert psr.lookup(PANE)["effective_source"] == "provider"
    canary_ok(monkeypatch)
    assert pc.tick([_pane()])[PANE] == {"bound": "hook"}


def test_hook_ledger_silent_at_the_timeout_is_a_visible_fallback(chatdir, tmp_path,
                                                                 monkeypatch):
    """The trap's runtime twin: the canary PASSED, the pane PROMPTED long ago, and no
    SessionStart payload ever arrived — the hook did not fire for this pane. Terminal, visible,
    nothing guessed. (The prompt is part of the verdict since 2026-08-16: before one, the hook
    cannot have fired and there is nothing to condemn — the test below.)"""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    ptyd_ledger(monkeypatch, "hi", first_at=1.0)     # prompted at the epoch: long past 120 s
    canary_ok(monkeypatch)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "hook_ledger_silent"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "hook_ledger_silent"


# ------------------------------------------------- the bind window belongs to the EVIDENCE
#
# THE LIVE DEFECT (2026-08-16, this card, scratch pane 233d3b96a9eb): agy writes the SessionStart
# payload when it CREATES THE CONVERSATION — at the pane's first prompt, not at process start
# (spawn 17:43:50, payload stamped 17:46:10, the same second as the first prompt). The window ran
# from the SPAWN, so the pane was condemned `hook_ledger_silent` at 17:45:50, twenty seconds
# before its correct binding landed, and was demoted to the screen sweep for good — which served
# that pane's 6,804-character story as 6,755 characters with every paragraph break gone.

def test_a_pane_that_has_NOT_PROMPTED_is_never_condemned_by_the_bind_window(chatdir, tmp_path,
                                                                            monkeypatch):
    """The card's defect, pinned: an ancient pane with an EMPTY input ledger cannot have a hook
    payload yet, so it waits — visibly — instead of falling back permanently."""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")     # hours past the shipped timeout
    ptyd_ledger(monkeypatch)                                # still at its composer
    canary_ok(monkeypatch)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "hook_awaiting_first_prompt"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider", "the pane was demoted with no evidence in"
    assert rec_["fallback_reason"] == ""
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    # THE VISIBLE-PENDING MANDATE: a waiting pane says WHY it is waiting.
    assert rec_["binding_pending_reason"] == \
        ("binding_pending:hook_awaiting_first_prompt,the SessionStart payload cannot exist "
         "before this pane's first prompt")


def test_the_window_OPENS_at_the_first_prompt_and_the_late_payload_still_binds(chatdir, home,
                                                                               monkeypatch):
    """The live sequence, in order: the pane idles past the shipped timeout, then prompts, and
    the payload that follows seconds later binds it — the outcome the spawn clock destroyed."""
    token = bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    ptyd_ledger(monkeypatch)
    canary_ok(monkeypatch)
    assert pc.tick([_pane()])[PANE] == {"waiting": "hook_awaiting_first_prompt"}

    ptyd_ledger(monkeypatch, "hi", first_at=time.time())    # the operator finally types
    assert pc.tick([_pane()])[PANE] == {"waiting": "hook_ledger_empty"}, \
        "the window opened: an empty ledger is now a wait on the hook, not on the prompt"
    path = transcript_path(home)
    write_transcript(path, [user_input(0, "hi"), reply(1, "bound after the idle wait")])
    hook_ledger_row(token, CONV, transcript=path)
    assert pc.tick([_pane()])[PANE] == {"bound": "hook"}
    ledger_user("hi")
    tick2()
    assert "bound after the idle wait" in chat_text(chatdir)
    assert psr.lookup(PANE)["fallback_reason"] == ""


def test_the_window_still_CLOSES_120_seconds_after_the_first_prompt(chatdir, tmp_path,
                                                                    monkeypatch):
    """The fix moves the window's start, never removes it: a pane that prompted more than the
    shipped timeout ago and still has no payload falls back exactly as before."""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    canary_ok(monkeypatch)
    ptyd_ledger(monkeypatch, "hi", first_at=time.time() - (pc.BIND_TIMEOUT_S - 20))
    assert pc.tick([_pane()])[PANE] == {"waiting": "hook_ledger_empty"}, "still inside the window"
    ptyd_ledger(monkeypatch, "hi", first_at=time.time() - (pc.BIND_TIMEOUT_S + 1))
    assert pc.tick([_pane()])[PANE] == {"failed": "hook_ledger_silent"}
    assert psr.lookup(PANE)["fallback_reason"] == "hook_ledger_silent"


def test_a_ptyd_that_cannot_ANSWER_keeps_the_shipped_clock(chatdir, tmp_path, monkeypatch):
    """"ptyd did not answer" is not "the pane typed nothing" (`ledger_sends`' own rule). Our own
    read failing must not hold a pane pending forever, so the unmeasurable pane keeps today's
    spawn clock and today's verdict."""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    canary_ok(monkeypatch)
    ptyd_ledger(monkeypatch, None)
    assert pc.tick([_pane()])[PANE] == {"failed": "hook_ledger_silent"}
    assert psr.lookup(PANE)["effective_source"] == "screen"


def test_an_UNSTAMPED_ledger_row_keeps_the_shipped_clock_too(chatdir, tmp_path, monkeypatch):
    """A ledger with sends but no `at` stamp measures nothing: same fail direction."""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    canary_ok(monkeypatch)
    ptyd_ledger(monkeypatch, "hi", first_at=None)
    assert pc.tick([_pane()])[PANE] == {"failed": "hook_ledger_silent"}


@pytest.mark.parametrize("gap,first_seq", [(1, 0), (0, 2)], ids=["gap", "first_seq"])
def test_a_RETAINED_ledger_is_unmeasurable_and_keeps_the_shipped_clock(chatdir, tmp_path,
                                                                       monkeypatch,
                                                                       gap, first_seq):
    """AUDIT REWORK #1. `LedgerKey`'s contents mean nothing without `complete`: under retention
    `first_at` is the first SURVIVING send, LATER than the first committed one, so a window
    measured from it runs LONGER than the truth — and a ledger that keeps rolling would push the
    terminal `hook_ledger_silent` out for ever. Both retention shapes ptyd reports (a `gap`, and
    a `first_seq` past 1 on a from-the-top read) are unmeasurable, so an old pane still reaches
    its visible fallback on the shipped spawn clock."""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    canary_ok(monkeypatch)
    # The trap in its sharpest form: the surviving send is stamped RIGHT NOW, so a clock that
    # trusted it would read an age of ~0 and wait indefinitely.
    ptyd_ledger(monkeypatch, "a later surviving prompt", first_at=time.time(),
                gap=gap, first_seq=first_seq)
    age, prompted = pa.antigravity_bind_age(PANE, 999.0)
    assert (age, prompted) == (999.0, True), "an incomplete key must measure nothing"
    assert pc.tick([_pane()])[PANE] == {"failed": "hook_ledger_silent"}
    assert psr.lookup(PANE)["fallback_reason"] == "hook_ledger_silent"


def test_a_RETAINED_ledger_that_lost_EVERY_send_is_not_an_unprompted_pane(chatdir, tmp_path,
                                                                          monkeypatch):
    """The same rule at its other edge: prompts retention discarded still HAPPENED, so an
    incomplete ledger with no surviving row must never read as "this pane has not typed yet" —
    that reading would hold an old pane pending for the rest of its life."""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    canary_ok(monkeypatch)
    ptyd_ledger(monkeypatch, gap=3)
    assert pa.antigravity_bind_age(PANE, 999.0) == (999.0, True)
    assert pc.tick([_pane()])[PANE] == {"failed": "hook_ledger_silent"}


def test_a_COMPLETE_empty_ledger_is_still_the_unprompted_pane(chatdir, tmp_path, monkeypatch):
    """And the rule does not swallow the fix: a ledger with no hole and no rows is the pane at
    its composer, which waits."""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    canary_ok(monkeypatch)
    ptyd_ledger(monkeypatch)
    assert pa.antigravity_bind_age(PANE, 999.0) == (0.0, False)
    assert pc.tick([_pane()])[PANE] == {"waiting": "hook_awaiting_first_prompt"}


def test_an_unprompted_pane_does_not_burn_the_canary_verdict_either(chatdir, tmp_path,
                                                                     monkeypatch):
    """The canary is terminal AT THE TIMEOUT, and the timeout is the evidence's: a probe failing
    while the pane has never prompted must not condemn it either."""
    bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    ptyd_ledger(monkeypatch)
    canary_fail(monkeypatch, "canary_probe_timeout")
    assert pc.tick([_pane()])[PANE] == {"waiting": "hook_awaiting_first_prompt"}
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_ledger_sends_carries_the_first_committed_send_stamp():
    """The clock's source, read off ptyd's own committed ledger — the epoch of the FIRST send,
    ignoring rows with no stamp; None when the ledger is empty."""
    from observatory import ptyd_client
    from chat_history import vendor_ingest as vi

    log = {"ok": True, "seq": 2, "first_seq": 1, "gap": 0,
           "session_started_at": 100.0,
           "events": [{"seq": 1, "source": "observatory_sendbox", "at": 111.5, "text": "hi"},
                      {"seq": 2, "source": "direct_terminal", "at": 222.5, "text": "story"}]}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ptyd_client, "input_log", lambda pane_id: log)
        key = vi.ledger_sends("p")
        assert key.sends == ("hi", "story") and key.first_at == 111.5
        mp.setattr(ptyd_client, "input_log",
                   lambda pane_id: {"ok": True, "events": [], "first_seq": 0, "gap": 0})
        assert vi.ledger_sends("p").first_at is None
        mp.setattr(ptyd_client, "input_log",
                   lambda pane_id: {"ok": True, "first_seq": 1, "gap": 0,
                                    "events": [{"seq": 1, "text": "hi"}]})
        assert vi.ledger_sends("p").first_at is None, "an unstamped row invents no moment"


def test_hook_ledger_ambiguity_is_a_permanent_visible_fallback(chatdir, home, monkeypatch):
    """Two DISTINCT conversationIds in ONE pane's ledger (a conversation switch appended a
    second): never separated by guessing — terminal, visible, nothing bound."""
    token = bind_pending(minted_at="2026-08-15T08:00:00+03:00")
    for conv in (CONV, CONV_B):
        write_transcript(transcript_path(home, conv), [user_input(0, "hi")])
        hook_ledger_row(token, conv, transcript=transcript_path(home, conv))
    canary_ok(monkeypatch)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "hook_ledger_ambiguous"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "hook_ledger_ambiguous"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", "nothing was guessed"


def test_a_malformed_ledger_row_is_fail_closed(chatdir, tmp_path, monkeypatch):
    """The ledger is read FAIL-CLOSED: a line that does not parse is a shape change, not a
    row to skip past."""
    token = bind_pending()
    path = antigravity_hook.ledger_path_for(token)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("1786800000\t{not-json\n", encoding="utf-8")
    canary_ok(monkeypatch)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "hook_ledger_malformed:1"}
    assert psr.lookup(PANE)["effective_source"] == "screen"


def test_a_payload_without_transcript_path_is_fail_closed(chatdir, tmp_path, monkeypatch):
    token = bind_pending()
    payload_path = antigravity_hook.ledger_path_for(token)
    payload_path.parent.mkdir(parents=True, exist_ok=True)
    payload_path.write_text('1786800000\t{"conversationId": "%s"}\n' % CONV, encoding="utf-8")
    canary_ok(monkeypatch)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "hook_ledger_payload_missing_transcript_path"}


def test_a_workspace_mismatch_is_refused(chatdir, home, monkeypatch):
    """workspacePaths names the pane's workspaces as a SET (order unstable — measured): a
    payload whose set does NOT contain the pane's cwd is not this pane's conversation."""
    token = bind_pending()
    path = transcript_path(home)
    write_transcript(path, [user_input(0, "hi")])
    hook_ledger_row(token, CONV, transcript=path, ws=("/some/other/place",))
    canary_ok(monkeypatch)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "hook_ledger_workspace_mismatch"}
    assert psr.lookup(PANE)["effective_source"] == "screen"


def test_a_held_lock_disagreeing_with_the_hook_is_refused(chatdir, home, monkeypatch):
    """The presence lock corroborates, never binds by itself: the hook says one conversation,
    the pane's held lock names ANOTHER — positive contradictory evidence, refused."""
    token = bind_pending()
    path = transcript_path(home)
    write_transcript(path, [user_input(0, "hi")])
    hook_ledger_row(token, CONV, transcript=path)
    canary_ok(monkeypatch)
    monkeypatch.setattr(pa, "antigravity_session_fds", lambda pid: {"lock_ids": [CONV_B]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "hook_ledger_vs_presence_lock"}
    assert psr.lookup(PANE)["effective_source"] == "screen"


def test_a_held_lock_agreeing_with_the_hook_corroborates(chatdir, home, monkeypatch):
    token = bind_pending()
    path = transcript_path(home)
    write_transcript(path, [user_input(0, "hi"), reply(1, "corroborated by the lock")])
    hook_ledger_row(token, CONV, transcript=path)
    ledger_user("hi")
    canary_ok(monkeypatch)
    monkeypatch.setattr(pa, "antigravity_session_fds", lambda pid: {"lock_ids": [CONV]})
    assert pc.tick([_pane()])[PANE] == {"bound": "hook"}
    tick2()
    assert "corroborated by the lock" in chat_text(chatdir)


def test_two_antigravity_panes_bind_their_OWN_conversations(chatdir, home, monkeypatch):
    """The case the whole binding design exists for: two live agy panes, each with its OWN
    ledger (the per-pane env var is what makes the hook channel per-pane at all)."""
    ta = bind_pending("paneA00a6y101")
    tb = bind_pending("paneB00a6y102")
    pa_path = transcript_path(home, CONV)
    pb_path = transcript_path(home, CONV_B)
    write_transcript(pa_path, [user_input(0, "hi"), reply(1, "reply for A")])
    write_transcript(pb_path, [user_input(0, "hi"), reply(1, "reply for B")])
    hook_ledger_row(ta, CONV, transcript=pa_path)
    hook_ledger_row(tb, CONV_B, transcript=pb_path)
    ledger_user("hi", "paneA00a6y101", pid=101); ledger_user("hi", "paneB00a6y102", pid=202)
    canary_ok(monkeypatch)
    panes = [_pane("paneA00a6y101", pid=101), _pane("paneB00a6y102", pid=202)]
    report = pc.tick(panes)
    assert report["paneA00a6y101"] == {"bound": "hook"}
    assert report["paneB00a6y102"] == {"bound": "hook"}
    assert psr.lookup("paneA00a6y101")["session_uuid"] == CONV
    assert psr.lookup("paneB00a6y102")["session_uuid"] == CONV_B
    pc.tick(panes); pc.tick(panes)
    texts = {f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")}
    joined = "\n".join(texts)
    assert "reply for A" in joined and "reply for B" in joined
    for t in texts:
        assert not ("reply for A" in t and "reply for B" in t), "a pane read the other's file"


def test_restart_reattach_reverification_only_condemns_positive_evidence(chatdir, tmp_path,
                                                                         monkeypatch):
    """Once per coordinator process the bound conversation is re-verified against the pane's
    held locks. A non-empty held set that EXCLUDES the recorded id is a verdict (the pane's
    live conversation moved); an empty set (idle at the composer, a real state) is not."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_transcript(path, [user_input(0, "hi"), reply(1, "the reply")])
    monkeypatch.setattr(pa, "antigravity_session_fds", lambda pid: {"lock_ids": [CONV_B]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "bound_transcript_not_held_by_pane"}
    assert psr.lookup(PANE)["effective_source"] == "screen"
    assert "the reply" not in chat_text(chatdir)


def test_restart_reattach_tolerates_an_empty_held_set(chatdir, tmp_path, monkeypatch):
    path = bind(tmp_path)
    ledger_user("hi")
    write_transcript(path, [user_input(0, "hi"), reply(1, "still written")])
    monkeypatch.setattr(pa, "antigravity_session_fds", lambda pid: {"lock_ids": []})
    tick2()
    assert "still written" in chat_text(chatdir)
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_antigravity_session_fds_walks_the_real_proc_tree(tmp_path):
    """No mocks: this very process holds a presence-lock-shaped tmp file open; the enumerator
    must find it through the real /proc, and only while the path matches the declared shape."""
    lock = (tmp_path / ".gemini" / "antigravity-cli" / "presence" / f"{CONV}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("", encoding="utf-8")
    noise = tmp_path / ".gemini" / "antigravity-cli" / "presence" / "not-a-uuid.lock"
    noise.write_text("", encoding="utf-8")
    with open(lock, encoding="utf-8") as held, open(noise, encoding="utf-8") as held_noise:
        found = pa.antigravity_session_fds(os.getpid())
        assert found == {"lock_ids": [CONV]}
    assert pa.antigravity_session_fds(os.getpid()) == {"lock_ids": []}, "nothing held, for real"
    assert pa.antigravity_session_fds(-1) is None
    assert held and held_noise, "kept open across the asserts"


# ------------------------------------------------------- the hook channel, unit-pinned

def test_ensure_hook_installed_merges_never_clobbers_and_is_idempotent(home):
    """The operator's config is never destroyed to make our lane work: an existing file keeps
    every other entry, ours is added, and a second call writes NOTHING (byte-identical)."""
    config_path = Path(antigravity_hook.hook_config_path())
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"operators-own": {"enabled": True, "Stop": [
        {"type": "command", "command": "/opt/x.sh", "timeout": 5}]}}), encoding="utf-8")
    assert antigravity_hook.ensure_hook_installed() == ""
    data = json.loads(config_path.read_text(encoding="utf-8"))
    assert "operators-own" in data, "an existing entry was clobbered"
    entry = data[antigravity_hook.HOOK_NAME]
    assert entry["enabled"] is True
    action = entry["SessionStart"][0]
    assert action["type"] == "command" and action["command"] == antigravity_hook.handler_path()
    after_first = config_path.read_bytes()
    assert antigravity_hook.ensure_hook_installed() == ""
    assert config_path.read_bytes() == after_first, "the idempotent path rewrote the file"


def test_ensure_hook_installed_never_overwrites_an_unparseable_config(home):
    config_path = Path(antigravity_hook.hook_config_path())
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("{not json\n", encoding="utf-8")
    assert antigravity_hook.ensure_hook_installed() == "hook_config_unparseable"
    assert config_path.read_text(encoding="utf-8") == "{not json\n", "left untouched"


def test_run_canary_pins_the_zero_hooks_shape_trap(monkeypatch):
    """The probe's JSON shape, pinned: `command.data.hooks[]` with name/source/actions — and
    the trap itself: exit 0, a hooks list WITHOUT ours, is a FAIL, never a pass."""
    class _Proc:
        returncode = 0
        stdout = json.dumps({"conversation_id": "", "status": "SUCCESS", "num_turns": 0,
                             "usage": {"total_tokens": 0},
                             "command": {"name": "hooks", "data": {"hooks": [
                                 {"name": antigravity_hook.HOOK_NAME, "enabled": True,
                                  "source": antigravity_hook.hook_config_path(),
                                  "actions": [{"event": "SessionStart", "type": "command",
                                               "command": antigravity_hook.handler_path(),
                                               "timeout_seconds": 10}]}]}}})
    monkeypatch.setattr(antigravity_hook.subprocess, "run", lambda *a, **k: _Proc())
    ok, detail = antigravity_hook.run_canary()
    assert ok is True and detail == "canary_ok"

    class _Trap:
        returncode = 0                    # the trap: exit 0, ZERO hooks listed
        stdout = json.dumps({"command": {"data": {"hooks": []}}})
    monkeypatch.setattr(antigravity_hook.subprocess, "run", lambda *a, **k: _Trap())
    ok, detail = antigravity_hook.run_canary()
    assert ok is False and detail == "canary_hook_not_loaded"

    class _Unparseable:
        returncode = 0
        stdout = "not json"
    monkeypatch.setattr(antigravity_hook.subprocess, "run", lambda *a, **k: _Unparseable())
    assert antigravity_hook.run_canary() == (False, "canary_probe_unparseable")


def test_read_ledger_is_fail_closed_and_tolerant_of_absence(tmp_path):
    rows, diagnostic = antigravity_hook.read_ledger(tmp_path / "absent.ndjson")
    assert rows == [] and diagnostic == "", "absent reads as 'no rows yet', never a verdict"
    ledger = tmp_path / "l.ndjson"
    ledger.write_text('1786800000\t{"conversationId": "x"}\nnot-json\n', encoding="utf-8")
    rows, diagnostic = antigravity_hook.read_ledger(ledger)
    assert diagnostic == "hook_ledger_malformed:2"
    assert len(rows) == 1, "the good rows before the bad one are still returned"


# ------------------------------------------------------- THE CARD'S SEQUENCE, BOTH DOORS
#
# Live-proven on two scratch agy 1.1.13 panes on 2026-08-16, both ingress doors each way round:
# pane 3191d150f404 (send-box greeting, direct-terminal story of 15,226 characters,
# direct-terminal follow-up) and pane 36c28f313ea0 (the doors reversed, 5,648 characters). Each
# served three prompts and three replies BYTE-IDENTICAL to its own transcript_full rows, exactly
# once, in order, under `provider_antigravity#0..#2`, with `hold_reason` absent throughout.
# The timing shape below is agy's own, measured on those panes: a turn's reply reaches the file
# in ONE content row at completion (17:48:50 -> the whole 15,226 characters at 17:49:06), so
# through the whole generation the file ends on the prompt — which `tail_ends_on_text_antigravity`
# reads as "the reply has not arrived", and the lane waits rather than settling an empty turn.

def test_the_cards_both_doors_story_sequence_is_complete_and_in_order(chatdir, tmp_path):
    """THE CARD'S EXACT SEQUENCE: short greeting through the SEND BOX, `tell me a long story
    about a lighthouse` through the DIRECT TERMINAL (streamed to completion), short follow-up
    through the direct terminal — every reply present exactly once, in order, nothing held."""
    path = bind(tmp_path)

    # 1. the greeting, through the SEND BOX door.
    ledger_user("hi", source="observatory_sendbox")
    write_transcript(path, [user_input(0, "hi"), reply(1, "Hi there! How can I help you today?")])
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1

    # 2. the story prompt, through the DIRECT TERMINAL door. agy writes the reply row only when
    #    the turn completes, so for the whole generation the file ends on the prompt.
    ledger_user("tell me a long story about a lighthouse", source="direct_terminal")
    head = [user_input(0, "hi"), reply(1, "Hi there! How can I help you today?"),
            user_input(2, "tell me a long story about a lighthouse")]
    write_transcript(path, head)
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    assert chat_text(chatdir).count("- assistant") == 1, \
        "an empty turn must never settle while the reply row does not exist yet"
    story = ("The Sentinel of Cape Wrath\n\n"
             + "\n\n".join(f"Paragraph {n}: the beam swept the black water." for n in range(60)))
    write_transcript(path, head + [reply(3, story)])
    tick2()

    # 3. the follow-up, through the DIRECT TERMINAL door again.
    ledger_user("okey thanks", source="direct_terminal")
    write_transcript(path, head + [reply(3, story), user_input(4, "okey thanks"),
                                   reply(5, "You're welcome! Let me know if you need anything.")])
    report = tick2()

    text = chat_text(chatdir)
    assert text.count("- user") == 3 and text.count("- assistant") == 3
    assert text.count(story) == 1, "the long reply, once and whole"
    assert "Hi there! How can I help you today?" in text and "You're welcome!" in text
    for i in range(3):
        assert f"[provider_antigravity#{i}]" in text
        assert i == 0 or text.index(f"provider_antigravity#{i}") \
            > text.index(f"provider_antigravity#{i - 1}")
    # THE MIXED INGRESS IS PART OF THE PIN, not decoration: alignment runs off the ledger, and
    # the ledger records the DOOR. One send-box turn, then two direct-terminal turns.
    assert text.count("[observatory_sendbox#") == 1
    assert text.count("[direct_terminal#") == 2
    assert text.index("[observatory_sendbox#") < text.index("[direct_terminal#")
    assert report[PANE]["held_for_alignment"] == 0
    assert report[PANE]["unowned_replies"] == 0
    assert report[PANE]["hold_reason"] == ""
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider" and rec_["fallback_reason"] == ""
    assert not rec_["health"]["stopped"]


def test_the_cards_story_sequence_with_the_DOORS_REVERSED(chatdir, tmp_path):
    """The same sequence the other way round — pane 36c28f313ea0's live order (direct-terminal
    greeting, send-box story, send-box follow-up). Alignment is blind to the door by design;
    this is what proves it."""
    path = bind(tmp_path)
    ledger_user("hi", source="direct_terminal")
    write_transcript(path, [user_input(0, "hi"), reply(1, "Hello! How can I help you today?")])
    tick2()

    ledger_user("tell me a long story about a lighthouse", source="observatory_sendbox")
    head = [user_input(0, "hi"), reply(1, "Hello! How can I help you today?"),
            user_input(2, "tell me a long story about a lighthouse")]
    write_transcript(path, head)
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    story = ("The Light at Marrow Point\n\n"
             + "\n\n".join(f"Paragraph {n}: the keeper counted four seconds." for n in range(80)))
    write_transcript(path, head + [reply(3, story)])
    tick2()

    ledger_user("okey thanks", source="observatory_sendbox")
    write_transcript(path, head + [reply(3, story), user_input(4, "okey thanks"),
                                   reply(5, "Anytime — glad you enjoyed it.")])
    report = tick2()

    text = chat_text(chatdir)
    assert text.count("- user") == 3 and text.count("- assistant") == 3
    assert text.count(story) == 1
    assert text.count("[direct_terminal#") == 1
    assert text.count("[observatory_sendbox#") == 2
    assert text.index("[direct_terminal#") < text.index("[observatory_sendbox#")
    assert report[PANE]["hold_reason"] == "" and report[PANE]["held_for_alignment"] == 0


def test_the_story_turn_lands_WHOLE_when_its_reply_arrives_in_fragments(chatdir, tmp_path):
    """The same sequence with the reply split across content rows (agy's multi-fragment shape —
    the live 15,226-character story arrived in one, but a tool-using turn interleaves them): one
    reply, in step order, once."""
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse", source="direct_terminal")
    parts = [f"Part {n}: the beam swept the black water." for n in range(6)]
    write_transcript(path, [
        user_input(0, "tell me a long story about a lighthouse"),
        reply(1, parts[0]), tool_step(2, "ls"), run_command(3), reply(4, parts[1]),
        reply(5, parts[2]), checkpoint(6), reply(7, parts[3]), reply(8, parts[4]),
        reply(9, parts[5]),
    ])
    report = tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    body = text.split("- assistant", 1)[1]
    for n in range(5):
        assert body.index(parts[n]) < body.index(parts[n + 1]), "fragments out of step order"
    assert "SECRET-COMMAND-OUTPUT" not in text, "a tool row is never conversation"
    assert report[PANE]["unowned_replies"] == 0 and report[PANE]["hold_reason"] == ""


# ----------------------------------------------------------------------- the pure record seam

def test_tail_settle_shape_matches_the_row_stream():
    """A finished turn ends on a content row; a fresh prompt ends on it; mid-loop the file
    ends on a tool step; a CHECKPOINT after the reply does not unsettle the finished turn."""
    assert pa.tail_ends_on_text_antigravity([user_input(0, "hi")]) is False
    assert pa.tail_ends_on_text_antigravity([user_input(0, "hi"), reply(1, "answer")]) is True
    assert pa.tail_ends_on_text_antigravity(
        [user_input(0, "hi"), reply(1, "Starting."), tool_step(2)]) is False
    assert pa.tail_ends_on_text_antigravity(
        [user_input(0, "hi"), reply(1, "answer"), run_command(2, "x")]) is True
    assert pa.tail_ends_on_text_antigravity(
        [user_input(0, "hi"), reply(1, "answer"), checkpoint(2)]) is True
    assert pa.tail_ends_on_text_antigravity([]) is False


def test_format_health_requires_step_index_and_counts_unknown_types():
    assert pa.format_health_antigravity([user_input(0, "hi"), reply(1, "r")], CONV) == ""
    bad = reply(1, "r")
    del bad["step_index"]
    assert pa.format_health_antigravity([bad], CONV) == "required_identifier_missing:step_index"
    novel = [{"step_index": i, "source": "MODEL", "type": f"NOVEL_{i}", "status": "DONE",
              "created_at": "t"} for i in range(10)]
    assert pa.format_health_antigravity(novel, CONV) == "unknown_record_types:10/10"
    few = [user_input(0, "hi")] * 30 + novel[:2]      # under the threshold: tolerated
    assert pa.format_health_antigravity(few, CONV) == ""


def test_record_when_is_the_newest_member_stamp_noticed_not_written():
    group = {"uuids": ["step:1", "step:3"]}
    records = [user_input(0, "hi"), reply(1, "a"), reply(3, "b")]
    when = pa.record_when_antigravity(records, group)
    assert when is not None and ":03:30" in when.isoformat(), "the newest member's :30 second"
    assert pa.record_when_antigravity(records, {"uuids": []}) is None


# --------------------------------------------------------------------------- spawn planning

@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    # plan_spawn INSTALLS the SessionStart hook into ~/.gemini/config at spawn for antigravity
    # provider panes — never let a test write the operator's real config.
    monkeypatch.setenv("HOME", str(tmp_path))
    from operator_settings import store as _settings
    return _settings


@pytest.fixture
def spawns(monkeypatch):
    calls = []

    def _fake_spawn(argv, cwd, **kw):
        calls.append((list(argv), cwd, kw))
        return {"id": f"ptyd-fake-{len(calls)}", "label": kw.get("label")}
    monkeypatch.setattr(actions.ptyd_client, "spawn", _fake_spawn)
    return calls


def test_antigravity_spawn_under_provider_records_a_pending_binding_and_changes_NO_argv(
        settings, spawns):
    """agy has no mint flag (probed on 1.1.13's --help): the spawn argv is byte-for-byte
    today's, and the pane's record is a PENDING provider binding the discovery branch resolves.
    The plan ALSO installs the SessionStart hook (into the tmp HOME here) and hands the pane
    its per-pane ledger path in a scrub-safe env var."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("antigravity")
    assert r["ok"] is True
    argv, _, kw = spawns[0]
    assert argv == config.agent_argv("antigravity"), "no flag appended — none exists to append"
    rec = psr.lookup(r["pane_id"])
    assert rec is not None, "antigravity is governed by the setting now"
    assert rec["cli"] == "antigravity"
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "provider"
    assert rec["session_uuid"] == "" and rec["transcript_path"] == "", "bound AFTER spawn"
    assert rec["binding"] == "pending"
    assert rec["hook_token"], "the per-pane ledger token rides the record from spawn"
    env = kw.get("env") or {}
    ledger_env = env.get(antigravity_hook.LEDGER_ENV_VAR)
    assert ledger_env, "the pane env names the per-pane hook ledger"
    assert ledger_env.endswith(f"{rec['hook_token']}.ndjson")
    assert not antigravity_hook.LEDGER_ENV_VAR.startswith(("OBSERVATORY_", "PTYD_", "VTT_",
                                                           "STT_")), (
        "the name must survive BOTH scrub layers")
    installed = json.loads(Path(antigravity_hook.hook_config_path()).read_text(encoding="utf-8"))
    assert antigravity_hook.HOOK_NAME in installed, "the plan installed the SessionStart hook"
    assert installed[antigravity_hook.HOOK_NAME]["SessionStart"][0]["command"] == \
        antigravity_hook.handler_path()
    assert psr.provider_panes()[r["pane_id"]], "screen-demoted from spawn, like claude"


def test_antigravity_spawn_under_screen_stays_byte_for_byte_today(settings, spawns):
    r = actions.spawn_agent_pane("antigravity")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("antigravity")
    assert psr.lookup(r["pane_id"]) is None


def test_an_agy_resume_spawn_is_out_of_scope_and_says_so(settings, spawns, monkeypatch):
    """`-c` / `--continue` / `--conversation` own the conversation identity — claude's
    identity-flag rule on agy's own vocabulary: permanent visible screen."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("antigravity")
    monkeypatch.setattr(config, "agent_argv",
                        lambda agent: [*base, "--conversation", "abc-123"]
                        if agent == "antigravity" else base)
    r = actions.spawn_agent_pane("antigravity")
    rec = psr.lookup(r["pane_id"])
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "screen"
    assert "spawn_argv_carries_identity_flag" in rec["fallback_reason"]
    assert "--conversation" in rec["fallback_reason"]
    assert not psr.provider_panes()


def test_a_running_antigravity_pane_keeps_its_source_when_the_setting_flips(settings, spawns):
    r_screen = actions.spawn_agent_pane("antigravity")
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r_provider = actions.spawn_agent_pane("antigravity")
    settings.save({"chat_history": {"transcript_source": "screen"}})
    r_screen2 = actions.spawn_agent_pane("antigravity")
    assert psr.lookup(r_screen["pane_id"]) is None
    assert psr.lookup(r_screen2["pane_id"]) is None
    assert psr.lookup(r_provider["pane_id"])["effective_source"] == "provider"

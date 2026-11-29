"""The quiet-cursor pins — O1 (the memoized no-op save) + O1b (the persisted quiet_ticks clamp).

THE MEASURED PROBLEM (the 2026-08-14 research, two independent probes): on every ~8s provider
tick the coordinator rewrote its cursor through the atomic door — two fsyncs, file + parent dir —
even when the pane was fully quiet and the ONLY delta was the `quiet_ticks` integer. On the live
pane that write was 5.15 ms of a 5.72 ms quiet tick (90%), thousands of pointless fsync pairs per
pane per day. The fix has two halves, and neither works without the other:

    O1  — `_save_state` compares the outgoing cursor's canonical serialization against a
          process-local memo of what this process last loaded or wrote, and skips the write
          when they are identical. `_fail` clears the pane's memo so a failed pane's next save
          always hits disk. No durable state changes shape; a restart re-seeds from disk.
    O1b — the persisted `quiet_ticks` is clamped to `_STALL_TICKS + 1`, but ONLY while
          `tail_pending` is False: with no tail held, the counter's exact value has no reader
          that can tell 5 from 5000 (the settle tests want >= 1 and >= _STALL_TICKS, the
          divergence control wants >= 1), so clamping changes no behaviour and makes the quiet
          cursor genuinely byte-stable. While a tail IS held (kimi holds one for minutes and
          rewrites it at turn close) the count participates in settle behaviour and keeps
          counting, untouched.

FIXTURES, NOT REAL FILES — the claude/kimi record builders are IMPORTED from the two lane suites
(the idiom of `from test_vendor_ingest import SUPPORTED_CLIS`), so these pins ride on exactly the
shapes those lanes already pin. Every byte of content is invented; operator transcripts stay out
of Git history entirely, by standing rule.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import pathlib

import pytest

from observatory import config
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from chat_history import store

import test_provider_kimi as kimi
from test_provider_coordinator import (PANE, SESSION, _pane, bind, chain, chat_text,
                                       ledger_user, rec, text_block, write_jsonl)


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()
    pc._STATE_MEMO.clear()
    yield d
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()
    pc._STATE_MEMO.clear()


def _sig(path):
    """The cursor file's identity + content: a skipped write leaves all three untouched; a real
    write through the atomic door always lands on a FRESH inode (os.replace), whatever the
    mtime granularity."""
    st = path.stat()
    return (st.st_ino, st.st_mtime_ns, hashlib.sha1(path.read_bytes()).hexdigest())


def _settled_claude_pane(chatdir, tmp_path):
    """A provider-bound claude pane with one complete turn WRITTEN, ticked until its cursor has
    reached the clamp's fixed point — i.e. the byte-stable state a long-idle live pane sits in.
    """
    path = bind(tmp_path)
    ledger_user("go")
    first = chain(rec("user", body="go"), rec("assistant", [text_block("Done.")]))
    write_jsonl(path, first)
    pc.tick([_pane()])          # first sight of the file — not quiet yet
    pc.tick([_pane()])          # quiet: the tail settles, the reply is written
    assert "Done." in chat_text(chatdir), "fixture sanity: the turn landed"
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])      # persisted quiet_ticks climbs to the clamp, then saves stop
    cursor = pc._state_path(PANE, SESSION)
    assert cursor.is_file(), "fixture sanity: the cursor exists"
    return cursor, path, first


# --------------------------------------------------------------------- 1. the O1 pins

def test_ten_quiet_ticks_leave_the_cursor_file_UNTOUCHED(chatdir, tmp_path):
    """THE saving, pinned: a settled, quiet pane's cursor file is not rewritten — not renamed,
    not touched, not one byte — across ten ticks. Pre-fix this file was replaced twice-fsynced
    every single tick with only `quiet_ticks` moving."""
    cursor, _path, _first = _settled_claude_pane(chatdir, tmp_path)
    disk = json.loads(cursor.read_text(encoding="utf-8"))
    assert disk["tail_pending"] is False, "fixture sanity: nothing held"
    assert disk["quiet_ticks"] == pc._STALL_TICKS + 1, "the clamp's fixed point"
    sig = _sig(cursor)
    for _ in range(10):
        pc.tick([_pane()])
    assert _sig(cursor) == sig, "ten quiet ticks must not rewrite the cursor"


def test_a_GROWING_transcript_still_writes_the_cursor(chatdir, tmp_path):
    """The skip is a no-op-save, not a never-save: new bytes in the transcript change the cursor
    (last_size, the prefix seal, the written set) and the very next tick MUST hit disk."""
    cursor, path, first = _settled_claude_pane(chatdir, tmp_path)
    sig = _sig(cursor)
    ledger_user("again")
    second = chain(rec("user", body="again"), rec("assistant", [text_block("Done again.")]))
    # the real linked list spans turns — parent the new prompt at the old tail
    second[0]["parentUuid"] = first[-1]["uuid"]
    write_jsonl(path, first + second)
    pc.tick([_pane()])          # growth: not quiet — the cursor MUST move this tick
    assert _sig(cursor) != sig, "a changed cursor was left in memory only"
    pc.tick([_pane()])          # quiet: the new tail settles
    text = chat_text(chatdir)
    assert "Done again." in text and text.count("assistant") >= 2
    assert text.count("Done.") == 1, "the settled turn must not re-append"


def test_the_stall_release_still_fires_at_EXACTLY_its_threshold(chatdir, tmp_path):
    """An interrupted tail (no text-shaped ending) is written by the stall branch at
    `quiet_ticks >= _STALL_TICKS` — not one tick earlier, not one later. The clamp must never
    touch the counter while a tail is held, and it doesn't: `tail_pending` is True through the
    whole window."""
    path = bind(tmp_path)
    ledger_user("go")
    write_jsonl(path, chain(
        rec("user", body="go"),
        rec("assistant", [text_block("Half an answer, then Esc.")]),
        rec("assistant", [{"type": "tool_use", "id": "t2", "name": "Bash",
                           "input": {"command": "true"}}]),
    ))
    # Since 2026-10-02 claude's finished text is WRITTEN as it lands (`Adapter.tail_streams`),
    # so the text itself no longer marks the release. What the stall branch still decides — and
    # what this pins — is when the open turn is declared a finished reply: the recorded-turn
    # fact, and `tail_pending` dropping.
    for _ in range(pc._STALL_TICKS):
        pc.tick([_pane()])
    assert "Half an answer, then Esc." in chat_text(chatdir)
    assert "last_provider_turn_recorded" not in psr.lookup(PANE), \
        f"released before {pc._STALL_TICKS} quiet ticks — the threshold moved"
    assert pc._load_state(PANE, SESSION)["tail_pending"] is True
    pc.tick([_pane()])
    assert psr.lookup(PANE).get("last_provider_turn_recorded"), \
        "the stall release did not fire at its threshold"
    assert chat_text(chatdir).count("Half an answer, then Esc.") == 1
    disk = json.loads(pc._state_path(PANE, SESSION).read_text(encoding="utf-8"))
    assert disk["quiet_ticks"] == pc._STALL_TICKS, \
        "the counter reached the release exactly — never clamped mid-window"


# --------------------------------------------------------------------- 2. memo hygiene

def test_fail_clears_the_memo_so_the_next_save_hits_disk(chatdir, tmp_path):
    """A failed pane forfeits the no-op-save: `_fail` drops the memo entry, so the next
    `_save_state` writes even when the bytes would be identical."""
    cursor, _path, _first = _settled_claude_pane(chatdir, tmp_path)
    sig = _sig(cursor)
    record = psr.lookup(PANE)
    pc._fail(PANE, record, "test_evidence")
    assert str(cursor) not in pc._STATE_MEMO, "the failed pane's memo entry survived"
    pc._save_state(json.loads(cursor.read_text(encoding="utf-8")))   # identical content
    after = _sig(cursor)
    assert after != sig, "a post-fail save of identical bytes must STILL hit disk"
    assert after[2] == sig[2], "sanity: the content really was identical — only the write moved"


def test_a_restart_reseeds_the_memo_and_the_quiet_tick_still_skips(chatdir, tmp_path):
    """The memo is process-local by design: a restart wipes it, the first `_load_state` re-seeds
    it from the bytes on disk, and the very next quiet tick skips the write again — no warm-up
    write, and (the standing restart acceptance) zero re-appended turns."""
    cursor, _path, _first = _settled_claude_pane(chatdir, tmp_path)
    sig = _sig(cursor)
    chat_before = chat_text(chatdir)
    pc._STATE_MEMO.clear()      # <- the process restart: every process-local structure dies
    pc.tick([_pane()])
    assert _sig(cursor) == sig, "a restarted coordinator rewrote an unchanged cursor"
    assert chat_text(chatdir) == chat_before, "a restarted coordinator re-appended a turn"


# --------------------------------------------------------------------- 3. the kimi guard

def test_a_HELD_tail_counts_unclamped_and_persists_every_tick(chatdir, tmp_path):
    """kimi's settle counting, untouched: while `tail_pending` is True the clamp must NOT apply
    — the exact count participates in settle behaviour — so a held tail keeps counting past the
    clamp and every quiet tick still rewrites the cursor."""
    path = kimi.bind(tmp_path)
    kimi.write_wire(path, [kimi.meta(), kimi.prompt("hold this thought")])
    cursor = pc._state_path(kimi.PANE, kimi.SESSION)
    prev = None
    ticks = pc._STALL_TICKS + 3                     # deep past where a clamp would cap
    for _ in range(ticks):
        pc.tick([kimi._pane()])
        sig = _sig(cursor)
        if prev is not None:
            assert sig != prev, "a held tail must keep persisting every quiet tick"
        prev = sig
    disk = json.loads(cursor.read_text(encoding="utf-8"))
    assert disk["tail_pending"] is True, "fixture sanity: the tail never closed"
    assert disk["quiet_ticks"] == ticks - 1 > pc._STALL_TICKS + 1, \
        "a held tail's count was clamped — kimi's settle behaviour would change"


def test_a_CLOSED_kimi_tail_clamps_and_goes_byte_stable(chatdir, tmp_path):
    """The other half of the guard: once the tail closes and settles, `tail_pending` flips
    False, the clamp holds the persisted count at `_STALL_TICKS + 1`, and the cursor stops
    being rewritten."""
    path = kimi.bind(tmp_path)
    records = [kimi.meta(), kimi.prompt("hold this thought")]
    kimi.write_wire(path, records)
    kimi.ledger_user("hold this thought")
    records += [kimi.text_part("Held, then answered."),
                kimi.step_end(), kimi.turn_ended(), kimi.usage()]
    kimi.write_wire(path, records)
    pc.tick([kimi._pane()])     # growth — not quiet
    pc.tick([kimi._pane()])     # quiet + turn.ended: the tail settles on its close
    chatdir_files = sorted(chatdir.glob("*.md"))
    assert chatdir_files and "Held, then answered." in chatdir_files[0].read_text(
        encoding="utf-8"), "the kimi reply never landed"
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([kimi._pane()])
    cursor = pc._state_path(kimi.PANE, kimi.SESSION)
    disk = json.loads(cursor.read_text(encoding="utf-8"))
    assert disk["tail_pending"] is False
    assert disk["quiet_ticks"] == pc._STALL_TICKS + 1, "the clamp did not hold"
    sig = _sig(cursor)
    for _ in range(5):
        pc.tick([kimi._pane()])
    assert _sig(cursor) == sig, "a settled kimi pane is still rewriting its cursor"


# ------------------------------------------------------- 4. status-system non-interference

def test_a_tick_never_mutates_the_panes_list_it_is_handed(chatdir, tmp_path):
    """The panes rows belong to the status system's callers: the coordinator may READ a row
    (pid, cwd) but `last_activity`/`pane_width`/`pane_height` and friends must come through
    untouched — on a quiet tick AND on a busy one."""
    cursor, path, first = _settled_claude_pane(chatdir, tmp_path)
    panes = [_pane()]
    snapshot = copy.deepcopy(panes)
    pc.tick(panes)                                  # a quiet tick
    assert panes == snapshot, "a quiet tick reached into the pane rows"
    ledger_user("more")
    second = chain(rec("user", body="more"), rec("assistant", [text_block("More.")]))
    second[0]["parentUuid"] = first[-1]["uuid"]
    write_jsonl(path, first + second)
    pc.tick(panes)                                  # a busy tick (growth, a held turn)
    assert panes == snapshot, "a busy tick reached into the pane rows"


#: What the archiver-lane coordinator must never know exists: the ptyd screen machine, its pane
#: state record, and its activity timestamps. The coordinator runs off a FILE, in the archiver
#: loop; the status machine runs off the SCREEN, in the poller loop.
_FORBIDDEN = ("holo_terminal", "ptyd_client", "PaneState", "visual_state", "last_activity")


def _referenced_names(source: str) -> set:
    """Every name a module references: bare names, attribute names, and imports — the idiom of
    `test_vendor_is_binding_only.py`."""
    tree = ast.parse(source)
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    names |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
            names |= {alias.name for alias in node.names}
    return names


def test_provider_coordinator_references_no_status_system_symbol():
    names = _referenced_names(pathlib.Path(pc.__file__).read_text(encoding="utf-8"))
    hits = sorted(names & set(_FORBIDDEN))
    assert not hits, f"provider_coordinator references {hits} — the archiver lane must stay " \
                     "blind to the status system"


def test_the_ast_check_would_ACTUALLY_CATCH_a_reference():
    """The anti-vacuity pin (same rule as the vendor suite's): a detector that has never found
    anything proves nothing."""
    guilty = _referenced_names(
        "import ptyd_client\n"
        "from holo_terminal import capture\n"
        "state = PaneState()\n"
        "state.visual_state = row.last_activity\n")
    assert set(_FORBIDDEN) <= guilty, sorted(guilty)

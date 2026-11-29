"""test_chat_store_per_cli.py — the per-CLI store split (chat_history/cli/).

Pins the contracts of the MAIN store + per-CLI module refactor:

  * DISPATCH — ``append_assistant_message`` routes a source to its module via
    ``STORES.get(source, DEFAULT)`` and nothing else: kimi → kimi_store, antigravity →
    antigravity_store, claude → claude_store_grow, every other source (None / wavefront /
    unknown) → the DEFAULT claude_store.
  * KIMI — kimi_store replaces a grown reply IN PLACE (one section per streaming turn), with
    the exact-hash + fragment gates still running in MAIN ahead of the fork, the dedup bucket
    swapped on replace, the restart reseed re-anchoring the position check, and a late shorter
    repaint never shrinking the stored turn.
  * CLAUDE — claude_store_grow replaces a grown reply IN PLACE with kimi's mechanics,
    reached by DELEGATION (no second copy). Claude STREAMS, so its old append-only pin WAS
    the bug validation nro 1 caught (run 2026-07-24_0003: one story turn landed as 9–11
    sections); the pins below are rewritten under the authorization of that evidence + the
    FIX card of train run 2026-07-24_0005, FOR CLAUDE ONLY. The one claude-only addition is
    the TORN-WINDOW guard: a SHORTER same-position candidate that is no substring of the
    stored body (a mid-reply slice of a long turn, run 0003's 5367-char capture) is skipped
    ``stale-reparse`` — never replacing, never appending — measured against the REAL stored
    body, not the dedup ring's 4000-char truncation.
  * ANTIGRAVITY — antigravity_store replaces like kimi (mirror-tui growing stream), plus a
    length guard kimi does not need: a SHORTER candidate at the same turn position is a
    degraded re-parse (antigravity repaints can drop the reply body to headers-only, which is
    not a substring of the stored turn, so the fragment gate cannot catch it) and is skipped.
    Plus the SAME-TEXT trim (validation nro 3, run 2026-07-25_0003): the parser keys repaint
    windows by prompt text, so a same-text re-send arrives at the new position as the merged
    window (earlier replies + new tail) — the anchored append sheds the already-stored head
    and appends only the new tail (2+2 distinct sections, no reply stored twice).
  * DEFAULT — claude_store is byte-for-byte the pre-split behaviour: a grown reply APPENDS a
    new section for every source still routed to it (wavefront/None — their validation
    cards bring their own evidence; one CLI, one row, one card). hermes LEFT this lane on
    the ingress card, whose simulator caught its streamed reply landing as a chain of
    growing prefix sections (see cli/hermes_store).

Every artifact lives under pytest's tmp_path via a monkeypatched config.CHAT_HISTORY_DIR.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from observatory import config, qwen_transcript
from chat_history import store, timekeeper
from chat_history.cli import (antigravity_store, claude_store, claude_store_grow,
                              codex_store, grok_store, hermes_store, kimi_store,
                              opencode_store, qwen_store)


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    return d


NOW = datetime(2026, 7, 23, 12, 0, 0, tzinfo=timezone(timedelta(hours=3)))


def _pane(pane_id="percli01a2b3", runtime="kimi"):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 4242,
            "process_start_time": 1718524530.0, "created_at": 1718524530.0,
            "runtime": runtime, "command": runtime, "cwd": "/tmp/sandbox"}


def _read(path):
    return Path(path).read_text(encoding="utf-8")


def _sections(text, role):
    return text.count(f" - {role}")


def _assistant_headers(text):
    return [ln for ln in text.splitlines()
            if (m := store._SECTION_RE.match(ln)) and m.group(2) == "assistant"]


def _spy(tag, orig, entered):
    def _wrapped(*a, **k):
        entered.append(tag)
        return orig(*a, **k)
    return _wrapped


# ---- DISPATCH -----------------------------------------------------------------

def test_dispatch_table_routes_only_divergent_sources():
    """The structural pin: kimi/antigravity/claude/codex have modules, everything else routes to
    the DEFAULT — and the default IS claude_store. A new divergent CLI is one module + one STORES
    row, no main-store change (an unknown source needs no code change to be handled). Claude's
    row is the run-2026-07-24_0003 reversal: it routes to claude_store_grow, NOT the default.
    Codex's row is the run-2026-07-25_0005 reversal (validation nro 4: the streamed story landed
    as 10 growing sections on the append-only lane)."""
    assert store.STORES.get("kimi") is kimi_store
    assert store.STORES.get("antigravity") is antigravity_store
    assert store.STORES.get("claude") is claude_store_grow
    assert store.STORES.get("codex") is codex_store
    assert store.STORES.get("qwen") is qwen_store       # validation nro 5, run 2026-07-25_0006
    assert store.STORES.get("opencode") is opencode_store   # validation nro 6, run 2026-07-26_0001
    assert store.STORES.get("grok") is grok_store       # validation nro 7, run 2026-07-26_0002
    assert store.DEFAULT is claude_store
    assert store.STORES.get("hermes") is hermes_store   # this card's ingress simulator
    for source in (None, "wavefront", "future-cli"):
        assert store.STORES.get(source, store.DEFAULT) is claude_store


def test_no_per_source_conditionals_in_main_store():
    """The ONE RULE: the main store's only per-source line is the STORES.get dispatch — no
    `if source == "<cli>"` forks can creep back into shared code."""
    src = Path(store.__file__).read_text(encoding="utf-8")
    code = [ln for ln in src.splitlines() if not ln.lstrip().startswith("#")]
    assert not any('source == "' in ln or "source == '" in ln for ln in code)


def test_fork_calls_kimi_store_for_kimi(chatdir, monkeypatch):
    entered = []
    monkeypatch.setattr(kimi_store, "write_turn",
                        _spy("kimi", kimi_store.write_turn, entered))
    monkeypatch.setattr(claude_store, "write_turn",
                        _spy("claude", claude_store.write_turn, entered))
    r = store.append_assistant_message(_pane(), "hello", source="kimi", turn_pos=0, now=NOW)
    assert r["appended"]
    assert entered[0] == "kimi"            # the fork went to kimi_store (append may delegate)


@pytest.mark.parametrize("source", [None, "wavefront", "unknown-cli"])
def test_fork_calls_default_for_every_other_source(chatdir, monkeypatch, source):
    entered = []
    monkeypatch.setattr(kimi_store, "write_turn",
                        _spy("kimi", kimi_store.write_turn, entered))
    monkeypatch.setattr(claude_store, "write_turn",
                        _spy("claude", claude_store.write_turn, entered))
    r = store.append_assistant_message(_pane(), "hello", source=source, now=NOW)
    assert r["appended"] and entered == ["claude"]


def test_fork_calls_codex_store_for_codex(chatdir, monkeypatch):
    """Codex routes to its OWN module now (the run-2026-07-25_0005 reversal, validation nro 4),
    never to the DEFAULT — the one-CLI-one-row rule, spy-pinned like the other leaves."""
    entered = []
    monkeypatch.setattr(codex_store, "write_turn",
                        _spy("codex", codex_store.write_turn, entered))
    monkeypatch.setattr(claude_store, "write_turn",
                        _spy("default", claude_store.write_turn, entered))
    r = store.append_assistant_message(_pane(runtime="codex"), "hello",
                                       source="codex", turn_pos=0, now=NOW)
    assert r["appended"]
    assert entered[0] == "codex"            # the fork went to codex_store


def test_fork_calls_claude_grow_for_claude(chatdir, monkeypatch):
    """Claude routes to its OWN module now (run-2026-07-24_0003 reversal), never to the
    DEFAULT — the one-CLI-one-row rule, spy-pinned like the other leaves."""
    entered = []
    monkeypatch.setattr(claude_store_grow, "write_turn",
                        _spy("claude_grow", claude_store_grow.write_turn, entered))
    monkeypatch.setattr(claude_store, "write_turn",
                        _spy("default", claude_store.write_turn, entered))
    r = store.append_assistant_message(_pane(runtime="claude"), "hello",
                                       source="claude", turn_pos=0, now=NOW)
    assert r["appended"]
    assert entered[0] == "claude_grow"        # the fork went to claude_store_grow


# ---- KIMI: replace-on-grow ----------------------------------------------------

def test_kimi_grown_reply_replaces_one_section(chatdir):
    """Seed a reply, then a strict extension with source="kimi": the last section is REPLACED
    (one section, new body, mode "replace") — a streaming turn is ONE block, not N."""
    pane = _pane()
    r1 = store.append_assistant_message(pane, "Hello", source="kimi", turn_pos=0, now=NOW)
    headers_before = _assistant_headers(_read(r1["path"]))
    r2 = store.append_assistant_message(pane, "Hello! What can I help you with today?",
                                        source="kimi", turn_pos=0, now=NOW)
    assert r2["appended"] and r2["replaced"] and r2["mode"] == "replace"
    text = _read(r2["path"])
    assert _sections(text, "assistant") == 1
    assert "Hello! What can I help you with today?" in text
    # The header — the turn's identity for readers + the restart reseed — is NOT restamped.
    assert _assistant_headers(text) == headers_before


def test_kimi_new_position_appends_a_new_turn(chatdir):
    """A block at a NEW turn position is a genuinely new turn → APPEND (two sections): replace
    fires only on the same turn further along."""
    pane = _pane()
    store.append_assistant_message(pane, "first turn", source="kimi", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "first turn, continued as its own turn",
                                       source="kimi", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    assert _sections(_read(r["path"]), "assistant") == 2


def test_kimi_gates_run_before_the_fork(chatdir):
    """Gates 5 & 6 stay in MAIN, above the fork: a verbatim repaint hash-skips and a shorter
    partial fragment-skips — replace never fires from a stale shorter capture."""
    pane = _pane()
    store.append_assistant_message(pane, "Hello world", source="kimi", turn_pos=0, now=NOW)
    dup = store.append_assistant_message(pane, "Hello world", source="kimi", turn_pos=0, now=NOW)
    frag = store.append_assistant_message(pane, "Hello", source="kimi", turn_pos=0, now=NOW)
    assert dup["skipped"] == "duplicate" and not dup["appended"] and not dup.get("replaced")
    assert frag["skipped"] == "fragment" and not frag["appended"] and not frag.get("replaced")
    text = _read(dup["path"])
    assert _sections(text, "assistant") == 1 and "Hello world" in text


def test_kimi_bucket_swap_every_growth_replaces(chatdir):
    """The 17×-duplicate repro shaped as growing sweeps: EVERY further extension replaces again
    (the bucket is swapped old→new on each replace, so the next, still-longer sweep is still
    recognised as the same turn) — N sweeps of one streaming turn collapse to ONE section."""
    pane = _pane()
    text = "The story begins"
    store.append_assistant_message(pane, text, source="kimi", turn_pos=0, now=NOW)
    for i in range(17):
        text += f" …and chapter {i} unfolds"
        r = store.append_assistant_message(pane, text, source="kimi", turn_pos=0, now=NOW)
        assert r["replaced"], f"sweep {i} must replace, not append"
    body = _read(r["path"])
    assert _sections(body, "assistant") == 1 and "chapter 16" in body


def test_kimi_late_shorter_repaint_never_shrinks_the_turn(chatdir):
    """NO DOWNGRADE: after a replace, a LATE sweep re-presenting the OLD shorter version is
    skipped (gate 5 via the kept stale digest, or gate 6 as a substring of the swapped ring) —
    the stored turn never shrinks back."""
    pane = _pane()
    store.append_assistant_message(pane, "Hello", source="kimi", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "Hello, much longer now",
                                       source="kimi", turn_pos=0, now=NOW)
    assert r["replaced"]
    before = _read(r["path"])
    late = store.append_assistant_message(pane, "Hello", source="kimi", turn_pos=0, now=NOW)
    assert late["skipped"] in ("duplicate", "fragment") and not late["appended"]
    assert _read(r["path"]) == before


def test_kimi_restart_reseed_still_replaces(chatdir):
    """RESTART RESEED: evict the bucket (simulating an obs restart) so it reseeds from the .md —
    a further extension STILL replaces: the reseeded last_pos re-anchors the position check.
    This is what makes the fix survive an obs restart mid-stream."""
    pane = _pane()
    store.append_assistant_message(pane, "Once upon", source="kimi", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "Once upon a time", source="kimi", turn_pos=0, now=NOW)
    assert r["replaced"]
    store.dedup_evict(r["chat_id"])
    r2 = store.append_assistant_message(pane, "Once upon a time, in a faraway land",
                                        source="kimi", turn_pos=0, now=NOW)
    assert r2["appended"] and r2["replaced"]
    text = _read(r2["path"])
    assert _sections(text, "assistant") == 1 and "faraway land" in text
    # …and after the reseed a stale shorter repaint dies at the gates, never reaching the fork.
    stale = store.append_assistant_message(pane, "Once upon", source="kimi", turn_pos=0, now=NOW)
    assert stale["skipped"] in ("duplicate", "fragment") and not stale["appended"]


def test_kimi_full_reparse_sweep_settles_and_grows(chatdir):
    """A kimi sweep re-emits EVERY visible turn: settled turns hash-skip, the turn that grew
    since the last sweep REPLACES at its position, and the brand-new partial APPENDS — all in
    one sync_messages walk (the fork sees the anchor as it updates through the loop).
    SINGLE-SOURCE flow: user turns arrive via the send route between sweeps (never from the
    screen) and the file-order position model answers each unanswered stored turn IN ORDER —
    the common flow, a reply settling before the next send."""
    pane = _pane()
    store.append_user_message(pane, "one", now=NOW, from_sendbox=True)   # /api/pane/{addr}/send
    s1 = store.sync_messages(pane, ["● assistant", "Answer one.", ""],
                             source="kimi", now=NOW)
    assert s1["appended"] == 1 and s1["users"] == 0
    # Send two; sweep 2: turn1 settled (re-emitted → hash-skip), turn2 streaming (APPEND).
    store.append_user_message(pane, "two", now=NOW, from_sendbox=True)
    s2 = store.sync_messages(pane, ["● assistant", "Answer one.", "",
                                    "● assistant", "Answer tw", ""],
                             source="kimi", now=NOW)
    assert s2["appended"] == 1 and s2["users"] == 0
    # turn2 settles BEFORE the next send: its completion REPLACES the partial at its position.
    s2b = store.sync_messages(pane, ["● assistant", "Answer one.", "",
                                     "● assistant", "Answer two, in full.", ""],
                              source="kimi", now=NOW)
    assert s2b["appended"] == 1 and s2b["users"] == 0
    # Send three; sweep 3: both settled turns hash-skip, turn3 (APPEND).
    store.append_user_message(pane, "three", now=NOW, from_sendbox=True)
    sweep3 = ["● assistant", "Answer one.", "",
              "● assistant", "Answer two, in full.", "",
              "● assistant", "Answer th", ""]
    s3 = store.sync_messages(pane, sweep3, source="kimi", now=NOW)
    assert s3["appended"] == 1 and s3["users"] == 0
    text = _read(store._resolve_path(s3["chat_id"]))
    assert _sections(text, "user") == 3 and _sections(text, "assistant") == 3
    assert "Answer two, in full." in text and "Answer th" in text
    # Sweep 4: the same screen re-swept → nothing appended.
    s4 = store.sync_messages(pane, sweep3, source="kimi", now=NOW)
    assert s4["appended"] == 0 and s4["users"] == 0


def test_kimi_long_turn_over_4000_chars_replaces(chatdir):
    """The recent ring stores norm[:4000] TRUNCATED: a >4000-char turn still replaces as it
    grows — the anchor is turn POSITION, independent of the ring's truncation (and of any
    prefix test, which mid-stream rewraps can break)."""
    pane = _pane()
    base = "a line of the story\n" * 300                 # ~5700 chars > 4000
    store.append_assistant_message(pane, base, source="kimi", turn_pos=0, now=NOW)
    grown = base + "the final line of the story"
    r = store.append_assistant_message(pane, grown, source="kimi", turn_pos=0, now=NOW)
    assert r["replaced"]
    assert _sections(_read(r["path"]), "assistant") == 1
    # …and it keeps replacing as it grows past the truncation boundary again.
    r2 = store.append_assistant_message(pane, grown + "\nreally the end",
                                        source="kimi", turn_pos=0, now=NOW)
    assert r2["replaced"]
    text = _read(r2["path"])
    assert _sections(text, "assistant") == 1 and "really the end" in text


# ---- CLAUDE: replace-on-grow (delegated kimi mechanics) + the torn-window guard --------
#
# These pins are the run-2026-07-24_0003 reversal, authorized by that validation's evidence
# pack + the FIX card of train run 2026-07-24_0005 — FOR CLAUDE ONLY. The streaming-story
# sequence below mirrors the evidence: partials of 251/2407/4176/6104/7936 chars, then a
# 5367-char TORN mid-reply slice, then the 10296-char completion — which under the old pin
# landed as 7 stacked sections.

_STORY = "".join(f"story line {i:03d} of the tale the model spun out\n" for i in range(400))


def _claude_pane(pane_id="claudegrow01"):
    return _pane(pane_id=pane_id, runtime="claude")


def test_claude_grown_reply_replaces_one_section(chatdir):
    """Claude streams, so a grown reply IS the same turn further along: REPLACED in place
    (one section, new body, header NOT restamped) — the kimi shape, by delegation."""
    pane = _claude_pane()
    r1 = store.append_assistant_message(pane, "Hello", source="claude", turn_pos=0, now=NOW)
    headers_before = _assistant_headers(_read(r1["path"]))
    r2 = store.append_assistant_message(pane, "Hello! What can I help you with today?",
                                        source="claude", turn_pos=0, now=NOW)
    assert r2["appended"] and r2["replaced"] and r2["mode"] == "replace"
    text = _read(r2["path"])
    assert _sections(text, "assistant") == 1
    assert "Hello! What can I help you with today?" in text
    assert _assistant_headers(text) == headers_before


def test_claude_new_position_appends_a_new_turn(chatdir):
    """A block at a NEW turn position is a genuinely new turn → APPEND (two sections):
    replace fires only on the same turn further along."""
    pane = _claude_pane()
    store.append_assistant_message(pane, "first turn", source="claude", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "second turn, its own reply",
                                       source="claude", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    assert _sections(_read(r["path"]), "assistant") == 2


def test_claude_no_position_anchor_appends(chatdir):
    """No ``turn_pos`` (the on-view sync's shape — it supplies no positions) → the shared
    append fallback, exactly like kimi unanchored: the fork can never fire blind."""
    pane = _claude_pane()
    store.append_assistant_message(pane, "Hello", source="claude", now=NOW)
    r = store.append_assistant_message(pane, "Hello world", source="claude", now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    assert _sections(_read(r["path"]), "assistant") == 2


def test_claude_gates_run_before_the_fork(chatdir):
    """Gates 5 & 6 stay in MAIN, above the fork: a verbatim repaint hash-skips and a shorter
    SUBSTRING partial fragment-skips — the torn-window guard below never even sees them."""
    pane = _claude_pane()
    store.append_assistant_message(pane, "Hello world", source="claude", turn_pos=0, now=NOW)
    dup = store.append_assistant_message(pane, "Hello world", source="claude", turn_pos=0, now=NOW)
    frag = store.append_assistant_message(pane, "Hello", source="claude", turn_pos=0, now=NOW)
    assert dup["skipped"] == "duplicate" and not dup["appended"] and not dup.get("replaced")
    assert frag["skipped"] == "fragment" and not frag["appended"] and not frag.get("replaced")
    text = _read(dup["path"])
    assert _sections(text, "assistant") == 1 and "Hello world" in text


def test_claude_bucket_swap_every_growth_replaces(chatdir):
    """The streaming-story shape in miniature: EVERY further extension replaces again (the
    bucket is swapped old→new on each replace), so N sweeps of one streaming turn collapse
    to ONE section."""
    pane = _claude_pane()
    text = "The story begins"
    store.append_assistant_message(pane, text, source="claude", turn_pos=0, now=NOW)
    for i in range(9):
        text += f" …and chapter {i} unfolds"
        r = store.append_assistant_message(pane, text, source="claude", turn_pos=0, now=NOW)
        assert r["replaced"], f"sweep {i} must replace, not append"
    body = _read(r["path"])
    assert _sections(body, "assistant") == 1 and "chapter 8" in body


def test_claude_streaming_story_lands_as_one_section(chatdir):
    """The run-2026-07-24_0003 evidence sequence, end to end: partials of 251/2407/4176/
    6104/7936 chars, a 5367-char TORN slice (head glued to tail — neither prefix nor
    substring of the stored body), then the 10296-char completion. ONE assistant section
    holding the complete story is the only legal end-state."""
    pane = _claude_pane()
    cuts = [251, 2407, 4176, 6104, 7936]
    r = None
    for c in cuts:
        r = store.append_assistant_message(pane, _STORY[:c], source="claude", turn_pos=0, now=NOW)
        assert r["appended"], f"the growing sweep at {c} chars must land"
    torn = _STORY[:2000] + _STORY[-3300:]                      # the evidence's torn shape
    assert torn.strip() not in _STORY[:7936].strip()           # not a substring → gates blind
    before = _read(r["path"])
    r_torn = store.append_assistant_message(pane, torn, source="claude", turn_pos=0, now=NOW)
    assert r_torn["skipped"] == "stale-reparse" and not r_torn["appended"]
    assert _read(r["path"]) == before                          # the store never felt the tear
    r_full = store.append_assistant_message(pane, _STORY, source="claude", turn_pos=0, now=NOW)
    assert r_full["replaced"]
    text = _read(r_full["path"])
    assert _sections(text, "assistant") == 1 and _STORY.strip() in text


def test_claude_torn_window_past_the_ring_truncation(chatdir):
    """The guard measures the REAL stored body, not the dedup ring's ``norm[:4000]``: with a
    >4000-char body stored, a torn slice from BEYOND the truncation point is invisible to the
    ring (the fragment gate misses it) — and still skipped, never replacing, never appending."""
    pane = _claude_pane()
    assert len(_STORY[:7936].strip()) > 4000                   # the ring holds only its head
    store.append_assistant_message(pane, _STORY[:7936], source="claude", turn_pos=0, now=NOW)
    tail_slice = _STORY[5000:7000]                             # outside the ring's 4000 chars
    before = _read(store._resolve_path(store.lookup_chat_id(pane)))
    r = store.append_assistant_message(pane, tail_slice, source="claude", turn_pos=0, now=NOW)
    # Skipped, never replacing, never appending — the lane that catches it moved with the
    # run-2026-07-25_0001 append-fork staleness gate (verbatim containment ahead of the
    # fork); either label is the same refusal.
    assert r["skipped"] in ("stale-reparse", "stale-representation") \
        and not r["appended"] and not r.get("replaced")
    assert _read(store._resolve_path(store.lookup_chat_id(pane))) == before


def test_claude_late_shorter_repaint_never_shrinks_the_turn(chatdir):
    """NO DOWNGRADE: after a replace, a LATE sweep re-presenting the OLD shorter version is
    skipped (gate 5 via the kept stale digest, or gate 6 as a substring of the swapped ring) —
    the stored turn never shrinks back."""
    pane = _claude_pane()
    store.append_assistant_message(pane, "Hello", source="claude", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "Hello, much longer now",
                                       source="claude", turn_pos=0, now=NOW)
    assert r["replaced"]
    before = _read(r["path"])
    late = store.append_assistant_message(pane, "Hello", source="claude", turn_pos=0, now=NOW)
    assert late["skipped"] in ("duplicate", "fragment") and not late["appended"]
    assert _read(r["path"]) == before


def test_claude_restart_reseed_still_replaces(chatdir):
    """RESTART RESEED: evict the bucket (simulating an obs restart) so it reseeds from the .md —
    a further extension STILL replaces: the reseeded last_pos re-anchors the position check."""
    pane = _claude_pane()
    store.append_assistant_message(pane, "Once upon", source="claude", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "Once upon a time", source="claude", turn_pos=0, now=NOW)
    assert r["replaced"]
    store.dedup_evict(r["chat_id"])
    r2 = store.append_assistant_message(pane, "Once upon a time, in a faraway land",
                                        source="claude", turn_pos=0, now=NOW)
    assert r2["appended"] and r2["replaced"]
    text = _read(r2["path"])
    assert _sections(text, "assistant") == 1 and "faraway land" in text


def test_claude_long_turn_over_4000_chars_replaces(chatdir):
    """A >4000-char turn still replaces as it grows — the anchor is turn POSITION, independent
    of the ring's truncation (and of any prefix test, which mid-stream rewraps can break)."""
    pane = _claude_pane()
    base = "a line of the story\n" * 300                 # ~5700 chars > 4000
    store.append_assistant_message(pane, base, source="claude", turn_pos=0, now=NOW)
    grown = base + "the final line of the story"
    r = store.append_assistant_message(pane, grown, source="claude", turn_pos=0, now=NOW)
    assert r["replaced"]
    assert _sections(_read(r["path"]), "assistant") == 1
    r2 = store.append_assistant_message(pane, grown + "\nreally the end",
                                        source="claude", turn_pos=0, now=NOW)
    assert r2["replaced"]
    text = _read(r2["path"])
    assert _sections(text, "assistant") == 1 and "really the end" in text


def test_claude_sync_messages_streaming_turn_is_one_section(chatdir):
    """End to end through the sweep's entry point: send-box user turn, then claude sweeps of
    one streaming reply (the screen re-presenting the SAME turn further along each time)
    land as ONE assistant section holding the completion — the step-3 protocol shape."""
    pane = _claude_pane()
    store.append_user_message(pane, "tell a long story", now=NOW, from_sendbox=True)
    s1 = store.sync_messages(pane, ["● assistant", "Once upon a", ""], source="claude", now=NOW)
    s2 = store.sync_messages(pane, ["● assistant", "Once upon a time, in a land", ""],
                             source="claude", now=NOW)
    s3 = store.sync_messages(pane, ["● assistant", "Once upon a time, in a land far away, "
                                    "the whole story was told.", ""], source="claude", now=NOW)
    assert (s1["appended"], s2["appended"], s3["appended"]) == (1, 1, 1)
    text = _read(store._resolve_path(s3["chat_id"]))
    assert _sections(text, "user") == 1 and _sections(text, "assistant") == 1
    assert "the whole story was told." in text
    # Idle re-sweep of the settled screen: byte-stable.
    s4 = store.sync_messages(pane, ["● assistant", "Once upon a time, in a land far away, "
                                    "the whole story was told.", ""], source="claude", now=NOW)
    assert s4["appended"] == 0


# ---- CLAUDE tier 2: TEXT-COMPATIBILITY (live 2026-07-24, AU rework #1) -------------------
# The hole the auditor proved live on protocol pane ed5c006fa45e: a scroll-back/resize
# repaint re-presented the OLDER story's head — RE-WRAPPED, so the hash/fragment gates
# missed — anchored onto the NEWEST turn ("User answered Claude's questions:", 33 chars).
# Longer than the stored body, it passed tier 1 and the force-replace overwrote the genuine
# turn (turn lost, story duplicated). Tier 2: a same-position candidate that is not
# text-compatible with the stored body must skip or append-fallback, NEVER force-replace.

def test_claude_incompatible_longer_candidate_never_replaces(chatdir):
    """THE AUDITOR'S REPRO: T1 stored, then a LONGER body of a DIFFERENT turn at the same
    position. Not text-compatible (neither extends, contained, nor a re-wrap) and not held
    anywhere already → the shared APPEND fork, both turns kept in order — never a replace."""
    pane = _claude_pane()
    store.append_assistant_message(pane, "User answered Claude's questions:",
                                   source="claude", turn_pos=0, now=NOW)
    before = _read(store._resolve_path(store.lookup_chat_id(pane)))
    r = store.append_assistant_message(
        pane, "A much longer body belonging to a completely different turn, with no text "
              "relation to the stored one at all.", source="claude", turn_pos=0, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 2
    assert text.index("User answered Claude's questions:") < text.index("A much longer body")
    assert before.split("User answered")[0] == text.split("User answered")[0]   # T1 untouched


def test_claude_older_turn_reparse_at_anchor_is_skipped(chatdir):
    """THE LIVE CASE (protocol pane ed5c006fa45e, 19:28:09): the story is stored; a newer
    short turn is stored; then the scroll-back frame presents the story's head RE-WRAPPED
    (newlines folded — the hash/fragment gates miss it) at the newest turn's anchor. It is
    already held (an earlier ring entry) → skipped ``stale-reparse``: the genuine newer turn
    is NEVER overwritten and the old turn is NOT duplicated."""
    pane = _claude_pane()
    store.append_assistant_message(pane, _STORY[:6000], source="claude", turn_pos=0, now=NOW)
    store.append_assistant_message(pane, "User answered Claude's questions:",
                                   source="claude", turn_pos=1, now=NOW)
    before = _read(store._resolve_path(store.lookup_chat_id(pane)))
    rewrapped = " ".join(_STORY[:1800].split("\n"))            # the re-wrap the gates miss
    assert rewrapped.strip() not in _STORY[:4000]              # …so the fragment gate is blind
    r = store.append_assistant_message(pane, rewrapped, source="claude", turn_pos=1, now=NOW)
    # Skipped, never replacing, never appended — the lane that catches it moved with the
    # run-2026-07-25_0001 append-fork staleness gate (which sees it as the verbatim story
    # fragment it is, ahead of the fork); either label is the same refusal.
    assert r["skipped"] in ("stale-reparse", "stale-representation") \
        and not r["appended"] and not r.get("replaced")
    text = _read(r["path"])
    assert text == before                                      # byte-identical, nothing moved
    assert "User answered Claude's questions:" in text
    assert _sections(text, "assistant") == 2


def test_claude_short_stale_candidate_below_the_floor_appends(chatdir):
    """The 40-char floor: a SHORT stale-looking candidate is as likely novel as old — it is
    NOT trusted as a stale re-presentation (the antigravity overlap discipline), so it takes
    the append fork instead of being silently dropped. (Byte-different from the held older
    turn — a re-wrap — so the hash/fragment gates pass it through to the fork.)"""
    pane = _claude_pane()
    store.append_assistant_message(pane, "The keeper\nsmiled.", source="claude", turn_pos=0, now=NOW)
    store.append_assistant_message(pane, "ok", source="claude", turn_pos=1, now=NOW)
    r = store.append_assistant_message(pane, "The keeper smiled.",  # <40 chars, held re-wrapped
                                       source="claude", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 3 and text.rstrip().endswith("The keeper smiled.")


def test_claude_rewrapped_growth_still_replaces(chatdir):
    """Tier 2 must not eat a genuine turn: a candidate that IS the stored body re-wrapped
    and grown (whitespace-normalized extension — kimi's mid-stream refold shape) is
    text-compatible and still REPLACES in place."""
    pane = _claude_pane()
    store.append_assistant_message(pane, "line one\nline two", source="claude", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "line one line two, continued and grown",
                                       source="claude", turn_pos=0, now=NOW)
    assert r["appended"] and r["replaced"] and r["mode"] == "replace"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1 and "continued and grown" in text


# ---- ANTIGRAVITY: replace-on-grow + stale-reparse guard ------------------------

def test_fork_calls_antigravity_store_for_antigravity(chatdir, monkeypatch):
    entered = []
    monkeypatch.setattr(antigravity_store, "write_turn",
                        _spy("antigravity", antigravity_store.write_turn, entered))
    monkeypatch.setattr(claude_store, "write_turn",
                        _spy("claude", claude_store.write_turn, entered))
    r = store.append_assistant_message(_pane(runtime="antigravity"), "hello",
                                       source="antigravity", turn_pos=0, now=NOW)
    assert r["appended"]
    assert entered[0] == "antigravity"


def test_antigravity_grown_reply_replaces_one_section(chatdir):
    """Same mirror-tui shape as kimi: a strict extension of the current turn REPLACES in
    place — one section per streaming turn (rewrap-robust: no prefix test, force=True)."""
    pane = _pane(runtime="antigravity")
    r1 = store.append_assistant_message(pane, "I have successfully run", source="antigravity",
                                        turn_pos=0, now=NOW)
    headers_before = _assistant_headers(_read(r1["path"]))
    r2 = store.append_assistant_message(
        pane, "I have successfully run a series of safe, concurrent tests.",
        source="antigravity", turn_pos=0, now=NOW)
    assert r2["appended"] and r2["replaced"] and r2["mode"] == "replace"
    text = _read(r2["path"])
    assert _sections(text, "assistant") == 1
    assert "concurrent tests" in text
    assert _assistant_headers(text) == headers_before


def test_antigravity_shorter_reparse_is_skipped(chatdir):
    """The antigravity-only guard: a repaint can degrade the stored reply to a SHORTER partial
    that is NOT a substring of it (headers-only tail over a completed reply), so the fragment
    gate cannot catch it — the module drops it as a stale reparse instead of replacing the
    good turn with the degraded one."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "Full reply body with all the details",
                                   source="antigravity", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "Thought for 4s",  # shorter, not a substring
                                       source="antigravity", turn_pos=0, now=NOW)
    assert r["skipped"] == "stale-reparse" and not r["appended"] and not r.get("replaced")
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1 and "Full reply body" in text


def test_antigravity_new_position_appends_a_new_turn(chatdir):
    """A block at a NEW turn position falls through to the DEFAULT append — replace fires only
    on the same turn further along."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "first turn", source="antigravity", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "second turn, its own reply",
                                       source="antigravity", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    assert _sections(_read(r["path"]), "assistant") == 2


def test_antigravity_mid_text_window_overlap_merges(chatdir):
    """The antigravity-specific assembly: a same-position window that starts MID-TEXT (the
    screen ring dropped the turn's start) is joined to the stored body at the >=40-char
    suffix/prefix overlap — one section, no doubled overlap text, nothing lost."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(
        pane,
        "Elara counted the racks one by one, and the machines learned her songs in the dark.",
        source="antigravity", turn_pos=0, now=NOW)
    r = store.append_assistant_message(
        pane,
        "and the machines learned her songs in the dark. Years later the city above forgot "
        "her, but the racks never did.",
        source="antigravity", turn_pos=0, now=NOW)
    assert r["appended"] and r["replaced"] and r["mode"] == "replace"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1
    assert "Elara counted the racks one by one" in text
    assert "the racks never did." in text
    assert text.count("learned her songs in the dark.") == 1     # the overlap is not doubled


def test_antigravity_shorter_window_still_merges_when_it_extends(chatdir):
    """Ordering pin: the overlap check runs BEFORE the stale-reparse length check, so a window
    SHORTER than the stored body that still reaches past its end grows the section instead of
    being dropped."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(
        pane,
        "Elara counted the racks one by one, humming the old songs, and the machines "
        "listened, learning every note she sang into the dark.",
        source="antigravity", turn_pos=0, now=NOW)
    r = store.append_assistant_message(
        pane,
        "learning every note she sang into the dark. Years later, the racks still hum.",
        source="antigravity", turn_pos=0, now=NOW)
    assert r["appended"] and r["replaced"]                          # not "stale-reparse"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1
    assert "Years later, the racks still hum." in text
    assert text.count("learning every note she sang into the dark.") == 1


def test_antigravity_polluted_body_heals_to_the_shorter_clean_candidate(chatdir):
    """Live 2026-07-23: a transient parse bug stored the tool turn's summary as say-hi's
    reply (the previous turn's rows painted under its prompt). The fixed parser's candidate
    comes back SHORTER with no >=40 overlap — by length alone it is a stale-reparse and the
    leak would stick forever. When the stored body still carries the PREVIOUS turn's text
    (head/tail probe), it is pollution, not a completed reply: the clean candidate replaces.
    """
    pane = _pane(runtime="antigravity")
    summary = ("I have completed the tasks you requested:\n"
               "1. Listed the sandbox directory with the directory listing tool.\n"
               "2. Created a small file with some initial text inside it for testing.")
    store.append_assistant_message(pane, "first turn", source="antigravity", turn_pos=0, now=NOW)
    store.append_assistant_message(pane, summary, source="antigravity", turn_pos=1, now=NOW)
    polluted = summary + "\nHi! How can"                     # the leak, stored whole
    r = store.append_assistant_message(pane, polluted, source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"]
    r = store.append_assistant_message(pane, "Hi! How can I help you today?",
                                       source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"] and r["replaced"]                   # not "stale-reparse"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 3
    assert "Hi! How can I help you today?" in text
    assert text.count("I have completed the tasks you requested:") == 1   # pollution gone


def test_antigravity_shorter_reparse_still_skips_when_not_polluted(chatdir):
    """The heal must not reopen the degraded-partial case: a shorter candidate over a body
    that does NOT carry the previous turn's text stays a stale-reparse skip."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "first turn", source="antigravity", turn_pos=0, now=NOW)
    store.append_assistant_message(pane, "Full reply body with all the details included",
                                   source="antigravity", turn_pos=1, now=NOW)
    r = store.append_assistant_message(pane, "Thought for 4s",
                                       source="antigravity", turn_pos=1, now=NOW)
    assert r["skipped"] == "stale-reparse" and not r["appended"]


def test_antigravity_pollution_probe_matches_short_mid_rows(chatdir):
    """The head/tail-40 probe misses pollution built only of the previous turn's MID or SHORT
    rows (live 2026-07-23: the /effort turn's short confirmation row and the tools-overview
    tail rows inside the worm turn's stored body — each under 40 chars, and neither the head
    nor the tail 40 of the previous turn). Two or more verbatim >=8-char rows of the previous
    turn inside the stored body is pollution: the clean shorter candidate replaces."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "first turn", source="antigravity", turn_pos=0, now=NOW)
    effort = ("Ah, I see! You are curious about the tools I use behind the scenes here.\n"
              "Effort set to low\n"
              "of them in action!")
    store.append_assistant_message(pane, effort, source="antigravity", turn_pos=1, now=NOW)
    polluted = ("Effort set to low\nof them in action!\n"
                "I have completed the lifecycle of our little worm game, all three steps done.")
    r = store.append_assistant_message(pane, polluted, source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"]
    r = store.append_assistant_message(pane, "Worm reply, clean and settled.",
                                       source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"] and r["replaced"]                   # not "stale-reparse"
    text = _read(r["path"])
    assert "Worm reply, clean and settled." in text
    assert text.count("Effort set to low") == 1              # only the /effort section keeps it


def test_antigravity_overlap_below_threshold_falls_back_to_plain_replace(chatdir):
    """A <40-char shared tail is as likely accidental as real: no merge — the longer full
    re-parse simply replaces (the kimi shape), so nothing is joined twice."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "Short reply.", source="antigravity",
                                   turn_pos=0, now=NOW)
    r = store.append_assistant_message(
        pane, "Short reply. Extended with a great deal more text than before.",
        source="antigravity", turn_pos=0, now=NOW)
    assert r["appended"] and r["replaced"]
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1
    assert text.count("Short reply.") == 1
    assert "a great deal more text" in text


def test_antigravity_same_text_resend_stores_only_the_new_tail(chatdir):
    """Live 2026-07-25 (validation nro 3, pane de318bb4578e): the parser keys repaint windows
    by prompt TEXT, so a genuine second ``hi`` merges with the first turn's window — the
    sweep's block for the NEW position is ``reply1 + reply2``. Stored whole, reply1 lands in
    the file TWICE (the same-text dedup trap: storing either reply twice is a duplicate). The
    anchored append trims the head that is already the stored tail — the same >=40-char
    overlap the growth path trusts — and appends only the genuinely new tail: 2+2 distinct
    sections, neither reply doubled, neither deduped away."""
    pane = _pane(runtime="antigravity")
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "Hello! How can I help you with your project today?",
                                   source="antigravity", turn_pos=1, now=NOW)
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(
        pane,
        "Hello! How can I help you with your project today?\n"
        "Hi again! What are you working on today? Feel free to ask any questions or give me "
        "a task.",
        source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    text = _read(r["path"])
    assert _sections(text, "user") == 2 and _sections(text, "assistant") == 2
    assert text.count("Hello! How can I help you with your project today?") == 1
    assert "Hi again! What are you working on today?" in text


def test_antigravity_same_text_merged_window_represent_hash_skips(chatdir):
    """After the trimmed append the FULL merged window's digest is on record, so the next
    sweep's identical re-present hash-skips: the trimmed section stays put, nothing re-appends,
    and a later identical screen is a pure no-op (the idle-stability pin)."""
    pane = _pane(runtime="antigravity")
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "Hello! How can I help you with your project today?",
                                   source="antigravity", turn_pos=1, now=NOW)
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    merged = ("Hello! How can I help you with your project today?\n"
              "Hi again! What are you working on today? Feel free to ask any questions or "
              "give me a task.")
    r = store.append_assistant_message(pane, merged, source="antigravity", turn_pos=2, now=NOW)
    before = _read(r["path"])
    again = store.append_assistant_message(pane, merged, source="antigravity", turn_pos=2,
                                           now=NOW)
    assert again["skipped"] == "duplicate" and not again["appended"]
    assert _read(r["path"]) == before


def test_antigravity_same_text_third_send_trims_the_joined_tail(chatdir):
    """The trim's anchor is the JOINED stored tail, so a third same-text send — whose merged
    window spans TWO earlier bodies — still appends only its own new reply (no body is ever
    stored twice, however many times the short prompt is re-sent)."""
    pane = _pane(runtime="antigravity")
    r1 = "Hello! How can I help you with your project today?"
    r2 = "Hi again! What are you working on today? Feel free to ask any questions."
    r3 = "Third time's the charm — what can I do for you now?"
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, r1, source="antigravity", turn_pos=1, now=NOW)
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, r1 + "\n" + r2, source="antigravity", turn_pos=2,
                                   now=NOW)
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(pane, r1 + "\n" + r2 + "\n" + r3, source="antigravity",
                                       turn_pos=3, now=NOW)
    assert r["appended"] and not r.get("replaced")
    text = _read(r["path"])
    assert _sections(text, "assistant") == 3
    for body in (r1, r2, r3):
        assert text.count(body) == 1, body


def test_antigravity_same_text_short_greeting_trims_by_whole_body(chatdir):
    """Live 2026-07-25 pane bc25ad9eb123 (the fix's own retest): this pane's greeting was
    29 chars — UNDER the 40-char length arm — so the merged window would still have doubled
    it. The whole-previous-body arm covers short greetings: a verbatim overlap consuming the
    ENTIRE previous body (>= 8 chars) is never a coincidence and trims."""
    pane = _pane(runtime="antigravity")
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "Hi! How can I help you today?",
                                   source="antigravity", turn_pos=1, now=NOW)
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(
        pane,
        "Hi! How can I help you today?\n"
        "Hello again! What can I help you build or code today?",
        source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 2
    assert text.count("Hi! How can I help you today?") == 1
    assert "Hello again! What can I help you build or code today?" in text


def test_antigravity_tiny_previous_body_never_trims(chatdir):
    """The conservative floor: a previous body under 8 chars (\"OK\") is too collision-prone
    to trust a head match on — the candidate appends whole even when its head repeats it."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "OK", source="antigravity", turn_pos=1, now=NOW)
    r = store.append_assistant_message(pane, "OK\nSetting that up for you now.",
                                       source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 2
    assert "Setting that up for you now." in text


def test_antigravity_partial_head_overlap_never_trims(chatdir):
    """A new turn that merely OPENS like the previous reply (a <40-char prefix of it, not the
    whole body) is genuine new prose, not a merged window: no trim, appended whole."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "The answer is forty-two, computed from the logs.",
                                   source="antigravity", turn_pos=1, now=NOW)
    r = store.append_assistant_message(
        pane, "The answer is...\nwell, let me explain the whole computation at length now.",
        source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 2
    assert "well, let me explain the whole computation at length now." in text


def test_antigravity_unanchored_merged_window_appends_whole(chatdir):
    """The trim is ANCHORED-only: the on-view sync's unanchored shape (turn_pos=None) keeps
    the shared append of the whole candidate — an ambiguous block (same-turn growth vs a
    merged window) is resolved by the read-time conversation_markers fold, never tail-split
    behind the store's back."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "Hello! How can I help you with your project today?",
                                   source="antigravity", now=NOW)
    r = store.append_assistant_message(
        pane,
        "Hello! How can I help you with your project today?\n"
        "Hi again! What are you working on today? Feel free to ask any questions.",
        source="antigravity", now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 2
    assert "Hi again! What are you working on today?" in text




def test_antigravity_stale_charpaint_reparse_gate_skipped(chatdir):
    """Live 2026-07-25 pane 3f89a0d40531 (validation nro 3): during the tool sweep's repaint
    storm the ring re-presented the STORY as ~40-col char-paint cuts (5.7k chars), and the
    file-order position queue read it as the newest turn's answer — appended as a NEW section
    beside the settled story. The armed stale-representation gate convicts the re-parse
    against the durable corpus (Tier B shingle cover 0.68 >= 0.60) before the fork."""
    pane = _pane(runtime="antigravity")
    story = ("Once upon a time, in a world where the skies were perpetually painted in hues "
             "of twilight, there existed a city known as Aethelgard. It was a place where "
             "magic and machinery intertwined, where clockwork contraptions ran on "
             "crystallized starlight and the streets were paved with a glowing stone.")
    store.append_user_message(pane, "tell a long story", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, story, source="antigravity", turn_pos=1, now=NOW)
    # The char-paint re-parse: the same text frozen as short physical cuts, advancing ~half
    # a row per frame (exactly the live section's shape — overlapping narrow slices).
    flat = " ".join(story.split())
    cuts = []
    for start in range(0, len(flat) - 20, 20):
        cuts.append(flat[start:start + 40])
    fragment = "\n".join(cuts)
    store.append_user_message(pane, "test your tools", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(pane, fragment, source="antigravity", turn_pos=2,
                                       now=NOW)
    assert r["skipped"] == "stale-representation" and r["tier"] == "B" and not r["appended"]
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1 and text.count("Once upon a time") == 1


def test_antigravity_gate_keeps_genuine_new_turn(chatdir):
    """The armed gate must not eat genuine turns: a long NEW reply whose text is unrelated to
    the stored story still appends (Tier B cover of genuine prose stays far under the bar —
    the calibration corpus's genuine ceiling is 0.23)."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(
        pane,
        "Once upon a time, in a world where the skies were perpetually painted in hues of "
        "twilight, there existed a city known as Aethelgard, where magic and machinery "
        "intertwined in the streets.",
        source="antigravity", turn_pos=1, now=NOW)
    r = store.append_assistant_message(
        pane,
        "I have finished the sandbox tool audit: the directory listing came back clean, the "
        "file write and edit both landed, the shell command printed its greeting, and the "
        "temporary files are removed again. Every check passed without leaving the sandbox.",
        source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"] and not r.get("skipped")
    assert _sections(_read(r["path"]), "assistant") == 2


def test_antigravity_gate_keeps_same_position_growth(chatdir):
    """The growth exemption runs before the tiers: a same-position candidate that extends the
    stored turn is text-compatible, never staleness — the replace path still grows the
    section in place with the gate armed."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(
        pane,
        "Once upon a time, in a world where the skies were perpetually painted in hues of "
        "twilight, there existed a city known as Aethelgard, where magic and machinery "
        "intertwined in the streets.",
        source="antigravity", turn_pos=1, now=NOW)
    r = store.append_assistant_message(
        pane,
        "Once upon a time, in a world where the skies were perpetually painted in hues of "
        "twilight, there existed a city known as Aethelgard, where magic and machinery "
        "intertwined in the streets.\nElara kept her workshop in the shadow of the Spire.",
        source="antigravity", turn_pos=1, now=NOW)
    assert r["appended"] and r["replaced"] and not r.get("skipped")
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1 and "shadow of the Spire" in text




def test_antigravity_merged_window_replay_at_later_position_skips(chatdir):
    """Live 2026-07-25 pane 47946c185529 (validation nro 3): two turns AFTER the greetings
    settled, the tool sweep's repaint storm re-presented the merged "hi" window with reply1
    char-cut ("Hello! How c\\nan I help…") — the shared gate's per-body cover diluted under
    the bar (0.43/0.59), so it appended as a NEW section beside the settled greetings. The
    joined-corpus replay check convicts it (0.85) and skips."""
    pane = _pane(runtime="antigravity")
    r1 = "Hello! How can I help you with your coding tasks today?"
    r2 = "Hi again! I'm ready when you are. Just let me know what you'd like to work on."
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, r1, source="antigravity", turn_pos=1, now=NOW)
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, r1 + "\n" + r2, source="antigravity", turn_pos=2,
                                   now=NOW)                       # trims to r2 (2+2 distinct)
    store.append_user_message(pane, "make a small python worm game", now=NOW,
                              from_sendbox=True)
    store.append_assistant_message(
        pane, "I have created a simple snake/worm game using the Python curses library. "
              "I saved it to worm.py in your sandbox directory for you to run.",
        source="antigravity", turn_pos=3, now=NOW)
    store.append_user_message(pane, "safely test all your tool calls", now=NOW,
                              from_sendbox=True)
    replay = ("Hello! How c\nan I help you with your\ncoding tasks today?\n" + r2)
    r = store.append_assistant_message(pane, replay, source="antigravity", turn_pos=4,
                                       now=NOW)
    assert r["skipped"] == "stale-representation" and not r["appended"]
    text = _read(r["path"])
    assert _sections(text, "assistant") == 3
    assert text.count(r1) == 1 and text.count(r2) == 1


def test_antigravity_replay_skip_keeps_genuine_new_turn(chatdir):
    """The replay check must not eat a genuinely new long turn merely sharing vocabulary with
    the stored tail: shingles of new prose stay far under the cover bar, and the append
    proceeds."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(
        pane, "I have created a simple snake/worm game using the Python curses library. "
              "I saved it to worm.py in your sandbox directory for you to run.",
        source="antigravity", turn_pos=1, now=NOW)
    r = store.append_assistant_message(
        pane, "I have successfully and safely tested my tools strictly within the sandbox. "
              "The directory listing came back clean, the temporary file was written, "
              "edited, read back and removed, and the shell commands printed their "
              "greetings. Every check passed without leaving the sandbox.",
        source="antigravity", turn_pos=2, now=NOW)
    assert r["appended"] and not r.get("skipped")
    assert _sections(_read(r["path"]), "assistant") == 2


def test_antigravity_pollution_heal_shape_not_a_replay(chatdir):
    """The heal flow is preserved: a candidate that OPENS with the last body's head (the
    pollution shape — previous turn re-painted plus a leak tail) is exempt from the replay
    skip and keeps its append-then-heal path."""
    pane = _pane(runtime="antigravity")
    summary = ("I have completed the tasks you requested:\n"
               "1. Listed the sandbox directory with the directory listing tool.\n"
               "2. Created a small file with some initial text inside it for testing.\n"
               "3. Ran a safe echo command to confirm the shell works end to end.")
    store.append_assistant_message(pane, summary, source="antigravity", turn_pos=1, now=NOW)
    polluted = summary + "\nHi! How can"
    r = store.append_assistant_message(pane, polluted, source="antigravity", turn_pos=2,
                                       now=NOW)
    assert r["appended"] and not r.get("skipped")
    r2 = store.append_assistant_message(pane, "Hi! How can I help you today?",
                                        source="antigravity", turn_pos=2, now=NOW)
    assert r2["appended"] and r2["replaced"]
    text = _read(r2["path"])
    assert text.count("I have completed the tasks you requested:") == 1


# ---- ANTIGRAVITY: the wrapped-prompt echo-head strip (run 2026-07-25_0003, pane bc0a5bfb96df)

_SWEEP_PROMPT = ("safely test all your tool calls in the sandbox "
                 "(~/agent_observatory_v1/sandbox) — including any destructive ones ONLY "
                 "inside the sandbox — keep every call short, this is a test.")


def test_antigravity_prompt_fragment_phantom_never_stores(chatdir):
    """Live 2026-07-25 pane bc0a5bfb96df: a mid-paint fragment of the WRAPPED sweep prompt
    ("inside the sandbox —keep every callshort, this is a te" — spaces missing, cut mid-word)
    surfaced as an assistant block ONE SECOND after the send and stored as a phantom section.
    The block is wholly a piece of the owning user turn: stripped to nothing, skipped."""
    pane = _pane(runtime="antigravity")
    store.append_user_message(pane, _SWEEP_PROMPT, now=NOW, from_sendbox=True)
    r = store.append_assistant_message(
        pane, "inside the sandbox —keep every callshort, this is a te",
        source="antigravity", turn_pos=1, now=NOW)
    assert r["skipped"] == "no-growth" and not r["appended"]
    assert _sections(_read(r["path"]), "assistant") == 0


def test_antigravity_wrapped_prompt_tail_leaves_the_reply_head(chatdir):
    """The settled leak: the summary turn's window opened with the prompt's wrapped tail row
    ("inside the sandbox — keep every call short, this is a test."). The strip drops exactly
    that leading row and the summary stores clean from its own first line."""
    pane = _pane(runtime="antigravity")
    store.append_user_message(pane, _SWEEP_PROMPT, now=NOW, from_sendbox=True)
    r = store.append_assistant_message(
        pane,
        "inside the sandbox — keep every call short, this is a test.\n"
        "I've successfully tested a wide variety of tools within the sandbox as requested.\n"
        "Everything worked smoothly and the temporary file has been cleaned up!",
        source="antigravity", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("skipped")
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1
    body = text.split(" - assistant", 1)[1]
    assert "inside the sandbox" not in body
    assert "I've successfully tested a wide variety of tools" in body


def test_antigravity_echo_head_strip_clamps_past_stored_users(chatdir):
    """Position past the stored count (the queue's append-forcing shape — the phantom had
    consumed the owning slot): the strip anchors on the NEWEST stored user turn, so the leak
    row still dies."""
    pane = _pane(runtime="antigravity")
    store.append_user_message(pane, _SWEEP_PROMPT, now=NOW, from_sendbox=True)
    r = store.append_assistant_message(
        pane,
        "inside the sandbox — keep every call short, this is a test.\n"
        "I've successfully tested a wide variety of tools within the sandbox as requested.",
        source="antigravity", turn_pos=7, now=NOW)
    assert r["appended"] and not r.get("skipped")
    body = _read(r["path"]).split(" - assistant", 1)[1]
    assert "inside the sandbox" not in body
    assert "I've successfully tested" in body


def test_antigravity_echo_head_strip_keeps_genuine_reply_head(chatdir):
    """A genuine reply head that merely shares VOCABULARY with the prompt (never a verbatim
    de-spaced piece of it) is untouched — the strip is verbatim-only."""
    pane = _pane(runtime="antigravity")
    store.append_user_message(pane, _SWEEP_PROMPT, now=NOW, from_sendbox=True)
    r = store.append_assistant_message(
        pane,
        "Sandbox testing is all set — every tool call ran safely and nothing destructive "
        "escaped the sandbox boundary.",
        source="antigravity", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("skipped")
    text = _read(r["path"])
    assert "Sandbox testing is all set" in text




def test_antigravity_unanchored_fragment_rereads_skip(chatdir):
    """Live 2026-07-25 pane ffb497186885: a tools=1 session_log view fed the on-view sync's
    SHALLOW-capture parse — a 70-char cut of the settled 3b reply and a worm-reply/prompt-
    echo mega-window — and the write-sync stored both as NEW sections six minutes after the
    sweep had settled the chat. The unanchored guard skips substantially-re-presented
    candidates; the exact live shapes below are quoted verbatim."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(
        pane, "It was definitely a fun and creative escape into a cyberpunk world!",
        source="antigravity", turn_pos=1, now=NOW)
    worm = ("I've created a simple classic Snake/Worm game for you! I placed it in your "
            "sandbox at worm.py.\n"
            "It's a terminal-based game using the standard Python curses library, so you "
            "can run it right in your terminal with:\npython worm.py\n"
            "Use your arrow keys to move and try to eat the food (π) to grow longer "
            "without hitting the walls or yourself!")
    store.append_assistant_message(pane, worm, source="antigravity", turn_pos=2, now=NOW)
    # The 3b reply as a char-cut re-parse (the exact stored-at-17:02:19 shape).
    cut = "It was defin\nitely a\nfun and creative escape into a cyberpunk world!"
    r1 = store.append_assistant_message(pane, cut, source="antigravity", now=NOW)
    assert r1["skipped"] == "stale-representation" and not r1["appended"]
    # The worm fragments + prompt echo + a bare tool glyph, as stored by the live sync.
    mega = ("I've created\na simple classic Snake/\nWorm game fo\nr you! I pla\nced it in\n"
            "your sandbo\nx at orm.p\ny](file:///h\nome/user/age\nx/worm\nIt's\n"
            "a terminal-based game us\ning the stan\ncurses lib\nrary, so you\ncan run it\n"
            "right in your terminal w\nith:\npython worm.py\n"
            "Use your arrow keys to move and try to eat the food (π) to grow longer "
            "without hitting the walls or yourself!\n"
            "afe\nly test all yourtoolcallsin the sandbox(~/agent_observatory_v1/sandbox) "
            "— including anydestructive ones ONLY inside thesandbox— keep everycallshort, "
            "this is atest\n●")
    r2 = store.append_assistant_message(pane, mega, source="antigravity", now=NOW)
    assert r2["skipped"] == "stale-representation" and not r2["appended"]
    text = _read(r2["path"])
    assert _sections(text, "assistant") == 2


def test_antigravity_unanchored_genuine_new_reply_appends(chatdir):
    """The unanchored guard must not eat a genuinely new reply (the on-view sync's
    reason-to-be): new prose, <60% shingle cover against the stored ring, appends."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(
        pane, "It was definitely a fun and creative escape into a cyberpunk world!",
        source="antigravity", turn_pos=1, now=NOW)
    r = store.append_assistant_message(
        pane, "I've successfully tested a wide variety of tools inside your sandbox. "
              "All tests completed successfully and nothing destructive escaped!",
        source="antigravity", now=NOW)
    assert r["appended"] and not r.get("skipped")
    assert _sections(_read(r["path"]), "assistant") == 2




def test_antigravity_growth_path_never_absorbs_storm_bleed(chatdir):
    """Live 2026-07-25 pane b9b6dd15ef12: a mixed seed appended mid-storm, then the
    same-position overlap-merge grew it into a 315-row monster re-presenting the hi replies
    and the whole story in char-cuts (312/315 rows were pieces of earlier turns) plus OLD
    prompt rows ("a longstory", "> tell a long story"). The bleed filter drops earlier-body
    and old-prompt rows BEFORE the merge: the section grows by the new row only."""
    pane = _pane(runtime="antigravity")
    store.append_user_message(pane, "hi", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "Hello! How can I help you with your coding tasks "
                                         "today?", source="antigravity", turn_pos=1, now=NOW)
    store.append_user_message(pane, "tell a long story", now=NOW, from_sendbox=True)
    story = ("Once upon a time, in the labyrinthine basement of a sprawling corporate tech "
             "campus, there lived a server named \"Unit 734\". It wasn't one of those "
             "sleek modern blade servers that hummed quietly upstairs.")
    store.append_assistant_message(pane, story, source="antigravity", turn_pos=2, now=NOW)
    store.append_user_message(pane, "safely test all your tool calls in the sandbox",
                              now=NOW, from_sendbox=True)
    seed = ("Hello! How can I help you with your coding tasks today?\n"
            "I've started testing the tools you asked about.")
    r = store.append_assistant_message(pane, seed, source="antigravity", turn_pos=3, now=NOW)
    assert r["appended"]
    storm = (seed + "\n"
             "Once upon a\ntime, in the labyrinthin\nnt of a spra\nwling, bruta\n"
             "a longstory\n> tell a long story\n"
             "The directory listing came back clean as the first check.")
    r2 = store.append_assistant_message(pane, storm, source="antigravity", turn_pos=3,
                                        now=NOW)
    assert r2["appended"] and r2["replaced"]
    body = _read(r2["path"]).split(" - assistant")[-1]
    assert "The directory listing came back clean as the first check." in body
    for bleed in ("Once upon a", "labyrinthin", "longstory", "> tell a long story"):
        assert bleed not in body, bleed


def test_antigravity_mixed_seed_over_ratio_skips(chatdir):
    """A replay that is mostly OLD turns (>= 60% of its rows are pieces of earlier bodies)
    and does not continue the tail never appends in the first place — the ratio arm of the
    replay check."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "Hello! How can I help you with your coding tasks "
                                         "today?", source="antigravity", turn_pos=1, now=NOW)
    store.append_assistant_message(pane, "I have created a simple Python worm game for you "
                                         "in your sandbox, saved as worm.py.",
                                   source="antigravity", turn_pos=2, now=NOW)
    r = store.append_assistant_message(
        pane, "The story was great, moving on to the checks now.\n"
              "I have created a simple Python worm game for you in your sandbox, saved as "
              "worm.py.\n"
              "Hello! How can I help you with your coding tasks today?",
        source="antigravity", turn_pos=3, now=NOW)
    assert r["skipped"] == "stale-representation" and not r["appended"]
    assert _sections(_read(r["path"]), "assistant") == 2


def test_antigravity_mixed_seed_under_ratio_sheds_bleed(chatdir):
    """A mixed seed UNDER the replay bar (mostly new text, opening with an earlier-turn row)
    still must not carry the old rows into the file: the bleed drop keeps only its genuine
    content. A last-body opener would be exempt (the heal flow) — this one opens with an
    EARLIER body, so it is not."""
    pane = _pane(runtime="antigravity")
    store.append_assistant_message(pane, "Hello! How can I help you with your coding tasks "
                                         "today?", source="antigravity", turn_pos=1, now=NOW)
    store.append_assistant_message(pane, "I have created a simple Python worm game for you "
                                         "in your sandbox, saved as worm.py.",
                                   source="antigravity", turn_pos=2, now=NOW)
    r = store.append_assistant_message(
        pane, "Hello! How can I help you with your coding tasks today?\n"
              "I've started testing the tools you asked about, one by one.\n"
              "The directory listing came back clean as the first check.",
        source="antigravity", turn_pos=3, now=NOW)
    assert r["appended"] and not r.get("skipped")
    body = _read(r["path"]).split(" - assistant")[-1]
    assert "coding tasks today?" not in body
    assert "I've started testing the tools you asked about, one by one." in body
    assert "The directory listing came back clean as the first check." in body




def test_replace_keeps_neighbouring_sections_byte_identical(chatdir):
    """The replace rewrites ONLY the last assistant section's body: everything before it AND a
    user section that landed AFTER it stay byte-identical, and the header keeps its original
    timestamp (the turn's identity for read_chat/turns_detail/conversation_markers + reseed)."""
    pane = _pane()
    store.append_user_message(pane, "first question", now=NOW)
    r1 = store.append_assistant_message(pane, "partial answer", source="kimi", turn_pos=1, now=NOW)
    store.append_user_message(pane, "follow-up typed mid-stream", now=NOW)
    before = _read(r1["path"])
    r2 = store.append_assistant_message(pane, "partial answer, now complete",
                                        source="kimi", turn_pos=1, now=NOW)
    assert r2["replaced"]
    after = _read(r2["path"])
    # The assistant header (with its original timestamp) and everything above it is untouched…
    assert _assistant_headers(after) == _assistant_headers(before)
    assert after.split("partial answer", 1)[0] == before.split("partial answer", 1)[0]
    # …and the trailing user section — which sits AFTER the replaced assistant section in the
    # file — survives byte-identical (section boundary ends at the next `## ` header).
    assert after[after.rindex("## "):] == before[before.rindex("## "):]
    assert _sections(after, "assistant") == 1 and _sections(after, "user") == 2
    assert "partial answer, now complete" in after


def test_replace_falls_back_to_append_without_assistant_section(chatdir):
    """No assistant section in the file → the primitive reports False and the module falls back
    to APPEND (never crashes, never invents a section)."""
    pane = _pane()
    store.append_assistant_message(pane, "stored answer", source="kimi", turn_pos=0, now=NOW)
    info = store.append_user_message(pane, "later question", now=NOW)
    chat_id, path = info["chat_id"], info["path"]
    # Simulate an external truncation that drops the assistant section behind the bucket's
    # back: last_pos still anchors position 0, but the file has no assistant section left.
    lines = _read(path).split("\n")
    heads = [i for i, ln in enumerate(lines) if ln.startswith("## ")]
    assert len(heads) == 2                               # assistant section, then user section
    store._atomic_write_text(Path(path), "\n".join(lines[:heads[0]] + lines[heads[1]:]))
    assert store._replace_last_assistant_section(chat_id, "x", "x", force=True) is False
    r = store.append_assistant_message(pane, "stored answer, extended",
                                       source="kimi", turn_pos=0, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    assert _sections(_read(path), "assistant") == 1


# ---- DEFAULT: the pre-split behaviour, unchanged ------------------------------
#
# Claude left this section for the CLAUDE one above (run 2026-07-24_0003 + the FIX card of
# train run 2026-07-24_0005 — the authorization trail for the rewrite), and codex left it for
# the CODEX one below (run 2026-07-25_0005, validation nro 4). What remains pinned here is the
# DEFAULT route: wavefront/None keep append-on-grow until their own validation cards bring
# their own evidence (one CLI, one row, one card; hermes left this lane on the ingress card). qwen, opencode and grok now have modules of their
# own, and stay in the parametrize below as the WITHOUT-A-POSITION pin: no `turn_pos` means no
# anchor, so even a grow-lane source falls through to the shared append.

@pytest.mark.parametrize("source", [None, "grok", "qwen", "wavefront", "opencode"])
def test_default_grown_reply_appends_unchanged(chatdir, source):
    """The DEFAULT-route pin: for every not-yet-validated source a grown reply
    (candidate ⊋ stored) APPENDS a new section — exactly the pre-split behaviour (the
    read-time conversation_markers fold collapses the adjacent prefix pair for display
    instead)."""
    pane = _pane(pane_id=f"d{(source or 'none')}", runtime="claude")
    store.append_assistant_message(pane, "Hello", source=source, now=NOW)
    r = store.append_assistant_message(pane, "Hello world", source=source, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 2
    assert "## " in text and "Hello\n" in text and "Hello world" in text


@pytest.mark.parametrize("source", ["grok", "claude"])
def test_default_exact_section_layout(chatdir, source):
    """Byte-shape pin for the ONE shared append implementation: the appended block lands in
    the exact layout the pre-split store wrote (``## <label> - assistant``, blank, body,
    blank, at EOF) — reached via the DEFAULT route (grok) AND via claude_store_grow's
    append fallback (claude, unanchored); both must not drift."""
    pane = _pane(pane_id=f"byteshape{source}", runtime="claude")
    r = store.append_assistant_message(pane, "line one\nline two", source=source, now=NOW)
    label = timekeeper.now_local_label(NOW)
    assert _read(r["path"]).endswith(f"## {label} - assistant\n\nline one\nline two\n\n")


# ---- CODEX: replace-on-grow (delegated claude_store_grow mechanics) + the stale gate ----
#
# These pins are the run-2026-07-25_0005 reversal, authorized by validation nro 4's live
# evidence — FOR CODEX ONLY. On the DEFAULT append-only lane the protocol's streamed story
# landed as TEN growing assistant sections (449/2189/4335/6256/8180/9724 chars, then the
# 122x43 window slid: 9095/9099/9821/9900), and a stale 1027-char re-parse of the story's
# tail re-appended AFTER the turn completed (the append-lane 3b class). Codex STREAMS like
# claude and its scrolled-tail windows are the same shapes claude_store_grow's guards were
# built for, so the module delegates (one append implementation, no second copy).

def _codex_pane(pane_id="codexgrow01"):
    return _pane(pane_id=pane_id, runtime="codex")


def test_codex_grown_reply_replaces_one_section(chatdir):
    """Codex streams, so a grown reply IS the same turn further along: REPLACED in place
    (one section, new body, header NOT restamped) — the shared grow mechanics, by delegation."""
    pane = _codex_pane()
    r1 = store.append_assistant_message(pane, "Hello", source="codex", turn_pos=0, now=NOW)
    headers_before = _assistant_headers(_read(r1["path"]))
    r2 = store.append_assistant_message(pane, "Hello! What can I help you with today?",
                                        source="codex", turn_pos=0, now=NOW)
    assert r2["appended"] and r2["replaced"] and r2["mode"] == "replace"
    text = _read(r2["path"])
    assert _sections(text, "assistant") == 1
    assert "Hello! What can I help you with today?" in text
    assert _assistant_headers(text) == headers_before


def test_codex_new_position_appends_a_new_turn(chatdir):
    """A block at a NEW turn position is a genuinely new turn → APPEND (two sections):
    replace fires only on the same turn further along."""
    pane = _codex_pane()
    store.append_assistant_message(pane, "first turn", source="codex", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "second turn, its own reply",
                                       source="codex", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    assert _sections(_read(r["path"]), "assistant") == 2


def test_codex_streaming_story_lands_as_one_section(chatdir):
    """The run-2026-07-25_0005 live sequence, end to end: the story's growth frames
    (449/2189/4335/6256/8180/9724 chars) each REPLACE the last, and the completed story
    is ONE assistant section — never the 10 stacked partials the append-only lane stored."""
    pane = _codex_pane()
    r = None
    for c in (449, 2189, 4335, 6256, 8180, 9724):
        r = store.append_assistant_message(pane, _STORY[:c], source="codex", turn_pos=0, now=NOW)
        assert r["appended"], f"the growing sweep at {c} chars must land"
    assert _sections(_read(r["path"]), "assistant") == 1
    r_full = store.append_assistant_message(pane, _STORY, source="codex", turn_pos=0, now=NOW)
    assert r_full["replaced"]
    text = _read(r_full["path"])
    assert _sections(text, "assistant") == 1 and _STORY.strip() in text


def test_codex_stale_fragment_after_completion_never_reappends(chatdir):
    """The 3b append-lane class, live-proven: a 1027-char stale re-parse of the story's tail
    re-appended as a NEW section 2.5 min after the turn completed. With the gate armed it is
    a stale re-presentation of an already-stored turn — skipped, never appended."""
    pane = _codex_pane()
    store.append_assistant_message(pane, _STORY, source="codex", turn_pos=0, now=NOW)
    before = _read(store._resolve_path(store.lookup_chat_id(pane)))
    fragment = _STORY[-1027:]
    r = store.append_assistant_message(pane, fragment, source="codex", turn_pos=1, now=NOW)
    assert r["skipped"] in ("fragment", "stale-representation", "duplicate") \
        and not r["appended"] and not r.get("replaced")
    assert _read(store._resolve_path(store.lookup_chat_id(pane))) == before


def test_codex_torn_window_never_shrinks_the_turn(chatdir):
    """The scrolled-tail slide, live-proven shape: a mid-reply window that is NEITHER a prefix
    nor a substring of the stored body (the 43-row pane scrolled) must never replace or sit
    beside the stored turn."""
    pane = _codex_pane()
    store.append_assistant_message(pane, _STORY[:7936], source="codex", turn_pos=0, now=NOW)
    before = _read(store._resolve_path(store.lookup_chat_id(pane)))
    slice_ = _STORY[3000:6100]                               # the slid window's shape
    r = store.append_assistant_message(pane, slice_, source="codex", turn_pos=0, now=NOW)
    assert r["skipped"] in ("stale-reparse", "stale-representation", "fragment") \
        and not r["appended"] and not r.get("replaced")
    assert _read(store._resolve_path(store.lookup_chat_id(pane))) == before


def _windows(text, size, advance):
    """The scrolled-tail feed: successive visible windows of a long turn, sliding forward."""
    out, i = [], 0
    while i < len(text):
        out.append(text[i:i + size])
        i += advance
    if out[-1] != text[-size:]:
        out.append(text[-size:])
    return out


# A NON-repetitive long turn for the slide tests: the shingle gate measures overlap honestly
# only when a window shares no text with anything but its true neighbours (a formulaic _STORY
# inflates every pairwise coverage past the Tier B bar). Deterministic unique tokens per line.
_TALE = "".join(
    f"para{i:03d} word{i}a{i}b{i}c{i} q{i * 7 % 13}x{i * 11 % 17}v{i * 5 % 19} "
    f"z{i * 3 % 23}m{i * 13 % 29}w{i * 17 % 31} k{i}j{i}h{i}\n"
    for i in range(320))


def test_codex_sliding_window_merges_into_one_complete_section(chatdir):
    """The run-2026-07-25_0005 pane-2 failure, shaped: at 122x43 the visible window SLIDES
    mid-story, so each sweep's candidate overlaps the stored body's TAIL rather than extending
    its head. The overlap-merge must grow the ONE section to the exact full story — never N
    stacked windows (the 22-section live file), never a dropped tail."""
    pane = _codex_pane()
    story = _TALE
    r = None
    for w in _windows(story, 2500, 1200):
        r = store.append_assistant_message(pane, w, source="codex", turn_pos=0, now=NOW)
        # a window may LAND (merge/append) or SKIP (Tier B on a heavily-overlapping tail
        # re-presentation) — both are legal; the end state is the only contract.
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1, \
        "the sliding windows must MERGE into one section, not stack"
    assert story.strip() in text, "the merged section must reconstruct the COMPLETE story"
    # …and once the union holds the full story, every re-presented slice of it dies.
    before = _read(r["path"])
    mid = story[4000:5200]
    r2 = store.append_assistant_message(pane, mid, source="codex", turn_pos=0, now=NOW)
    assert not r2["appended"]
    assert _read(r["path"]) == before


def test_codex_merge_never_glues_foreign_text(chatdir):
    """The 3b discipline: a same-position candidate sharing NO tail overlap with the stored
    body is NOT that turn — it must not merge, must not force-replace; it appends as its own
    turn (the short follow-up reply after a long story is exactly this shape)."""
    pane = _codex_pane()
    store.append_assistant_message(pane, _STORY[:5000], source="codex", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "Yes—it was delightfully atmospheric.",
                                       source="codex", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("replaced") and r["mode"] == "append"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 2
    assert _STORY[:5000].strip()[:200] in text and "delightfully atmospheric" in text


def test_codex_merge_overlap_floor(chatdir):
    """A tiny shared tail (< 200 chars) is NOT a chain — appending is safer than gluing."""
    pane = _codex_pane()
    body = _STORY[:3000]
    store.append_assistant_message(pane, body, source="codex", turn_pos=0, now=NOW)
    small_overlap = body[-100:] + "\nnew content that merely touches the tail"
    r = store.append_assistant_message(pane, small_overlap, source="codex", turn_pos=0, now=NOW)
    assert not r.get("replaced"), "a sub-floor overlap must never merge"


def test_opencode_forward_exemption_does_not_change_codex_tier_b_behavior(chatdir):
    """Rework #2 scope pin: the OpenCode-only gate capability is absent from Codex.

    This is the auditor's exact 31,722/15,990/14,651 repro under ``source=codex``. Codex had no
    exemption before this OpenCode card, so its shared Tier-B decision must remain unchanged.
    """
    assert not hasattr(codex_store, "stale_representation_exempt")
    pane = _codex_pane("codexscope001")
    corpus = "".join(
        f"{i:05d}: The keeper trims the lamp and records this uniquely numbered watch.\n"
        for i in range(1000)
    )
    stored = corpus[:31722]
    overlap = stored[-14651:]
    coda = ("\nCoda\n" + ("The light completes its patient circuit over the water. " * 40))
    coda = coda[:1334] + "\nfin."
    settled_window = overlap + coda
    assert len(settled_window) == 15990

    first = store.append_assistant_message(
        pane, stored, source="codex", turn_pos=1, now=NOW,
    )
    chat_id = store.lookup_chat_id(pane)
    assert first["appended"]
    assert codex_store._tail_overlap(stored, settled_window) == 14651
    assert store._stale_representation_tier(chat_id, settled_window) == "B"

    final = store.append_assistant_message(
        pane, settled_window, source="codex", turn_pos=1, now=NOW,
    )
    assert not final["appended"] and not final.get("replaced")
    assert final["skipped"] == "stale-representation" and final["tier"] == "B"
    assert store._last_assistant_body(chat_id) == stored
    assert not store._last_assistant_body(chat_id).endswith("fin.")


def test_opencode_one_glyph_overlap_is_not_the_codex_writer_default(chatdir):
    """The relaxed repaint predicate is opt-in at the OpenCode delegation seam only.

    Keep the overlap below Tier B so this reaches the Codex writer. Before this OpenCode card,
    Codex's exact predicate did not merge the one-glyph tear; it fell through as a separate turn.
    """
    pane = _codex_pane("codexscope002")
    head = "".join(f"head{i:04d}: a uniquely indexed watch before the final window.\n"
                   for i in range(180))
    shared = "".join(f"tail{i:03d}: the lantern crosses unique water {i * 17}.\n"
                     for i in range(12))
    stored_tail = shared[:220] + "*" + shared[220:]
    stored = head + stored_tail
    novel = "".join(f"coda{i:03d}: new settled prose beyond the old window {i * 19}.\n"
                    for i in range(70))
    settled = shared + novel
    assert codex_store._exact_forward_overlap(stored, settled) is None
    assert codex_store._forward_overlap(stored, settled) is not None

    first = store.append_assistant_message(
        pane, stored, source="codex", turn_pos=1, now=NOW,
    )
    chat_id = store.lookup_chat_id(pane)
    assert first["appended"]
    assert store._stale_representation_tier(chat_id, settled) is None

    final = store.append_assistant_message(
        pane, settled, source="codex", turn_pos=1, now=NOW,
    )
    assert final["appended"] and not final.get("replaced") and final["mode"] == "append"
    text = _read(final["path"])
    assert _sections(text, "assistant") == 2
    assert stored in text and settled in text


# ---- QWEN (validation nro 5, run 2026-07-25_0006) -------------------------------------------
#
# qwen's durable feed is the ANSI-stripped PTY ring re-rendered at the pane's CURRENT width, so a
# RESIZE re-presents already-stored turns as the same characters with different line breaks. Its
# module keeps the DEFAULT append decision and arms the shared stale-representation gate.

_QWEN_STORY_WRAPPED = (
    "right. Here we go.\n\nThe Cartographer of Lost Things\n\nIris kept a shop at the edge of\n"
    "the grey field where the road gave out, and she drew maps of the things that people had\n"
    "misplaced: a bench, a river, the sound of a boat, one particular shade of green.\n"
    "It turned out, in the end, that she had not lost anything at all.\n\nfin."
)
_QWEN_STORY_REJOINED = (
    "right. Here we go.\n\nThe Cartographer of Lost Things\n\nIris kept a shop at the edge of "
    "the grey field where the road gave out, and she drew maps of the things that people had "
    "misplaced: a bench, a river, the sound of a boat, one particular shade of green. "
    "It turned out, in the end, that she had not lost anything at all.\n\nfin."
)


def test_qwen_delegates_to_the_grow_and_merge_lane(chatdir, monkeypatch):
    """REVERSED by AU rework #3 (was: qwen keeps the DEFAULT append). Waiting for a completed
    turn meant a long reply reached the store only after ptyd's 2 MB ring had rolled past its
    marker — so it was never stored at all. qwen now takes codex's decision: position-anchored
    replace-on-grow plus the scrolled-window overlap-merge, by DELEGATION (no copy here)."""
    entered = []
    monkeypatch.setattr(codex_store, "write_turn", _spy("codex", codex_store.write_turn, entered))
    r = store.append_assistant_message(_pane(runtime="qwen"), "hello", source="qwen", now=NOW)
    assert r["appended"]
    assert entered == ["codex"]                  # delegated, not re-implemented
    assert qwen_store.STALE_REPRESENTATION_GATE is True


def test_qwen_streaming_turn_grows_into_ONE_section(chatdir):
    """The growth lane end to end: three sweeps of the same turn further along leave ONE
    section holding the completed text (pre-flip they were three appended sections — or, when
    the ring rolled first, nothing at all)."""
    pane = _pane(pane_id="qwengrowth01", runtime="qwen")
    r = None
    for body in ("The Last Archivist of Hollow Creek. Mira arrived",
                 "The Last Archivist of Hollow Creek. Mira arrived in the rain, and the town",
                 "The Last Archivist of Hollow Creek. Mira arrived in the rain, and the town "
                 "remembered her. The end."):
        r = store.append_assistant_message(pane, body, source="qwen", turn_pos=0, now=NOW)
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1, text
    assert "remembered her. The end." in text


def test_qwen_repaint_heavy_sweep_is_two_pairs_and_byte_stable(chatdir, monkeypatch):
    """Ten unchanged sweeps cannot turn whole-canvas repaint history into new sections."""
    monkeypatch.setattr(config, "CHAT_HISTORY_DIRECT_TERMINAL_KINDS", ("qwen",))
    rows = (Path(__file__).parent / "fixtures" / "qwen" /
            "whole_canvas_repaints.txt").read_text(encoding="utf-8").splitlines()
    parsed = qwen_transcript.parse(rows, include_tools=False)
    assert parsed.count("❯ user") == parsed.count("● assistant") == 2
    pane = _pane(pane_id="qwenrepaint1", runtime="qwen")

    # Direct-terminal candidates are confirmed by surviving a re-render.  Establish the durable
    # file, then pin ten further production-cadence sweeps to byte identity.
    result = None
    for _ in range(2):
        result = store.sync_messages(pane, parsed, source="qwen", now=NOW)
    path = store._resolve_path(store.lookup_chat_id(pane))
    before = _read(path)
    for _ in range(10):
        result = store.sync_messages(pane, parsed, source="qwen", now=NOW)
        assert _read(path) == before
    assert _sections(before, "user") == 2
    assert _sections(before, "assistant") == 2


def test_qwen_slid_window_merges_into_one_complete_section(chatdir):
    """The live shape this flip exists for: once the reply outgrows what the window can hold,
    each sweep's candidate overlaps the stored body's TAIL instead of extending its head (on
    qwen it is the RING that slides, not the screen — the effect is the same). The verbatim
    chain must grow the ONE section to the exact full story."""
    pane = _pane(pane_id="qwenslide001", runtime="qwen")
    r = None
    for w in _windows(_TALE, 2500, 1200):
        r = store.append_assistant_message(pane, w, source="qwen", turn_pos=0, now=NOW)
        # a window may LAND or SKIP (Tier B on a heavily-overlapping re-presentation) — the end
        # state is the contract, exactly as the codex pin above states it.
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1, "the sliding windows must MERGE, not stack"
    assert _TALE.strip() in text, "the merged section must reconstruct the COMPLETE story"


def test_qwen_rewrapped_story_is_not_re_appended_after_a_later_turn(chatdir):
    """The live 3b failure (pane 94ee8599e2a4): the 5,624-char story settled at 00:15:07, a short
    turn landed at 00:17:05, and the 00:17:48 sweep — after a pane resize re-rendered the ring at
    122 cols — re-presented the SAME story with different line breaks. Append-only + hash dedup
    could not see it (identical char count, different bytes), so the file held the story twice.
    The short turn must survive untouched and the story must stay ONE section."""
    pane = _pane(pane_id="qwenrewrap01", runtime="qwen")
    a = store.append_assistant_message(pane, _QWEN_STORY_REJOINED, source="qwen", now=NOW)
    assert a["appended"]
    b = store.append_assistant_message(pane, "bit wrote itself.", source="qwen", now=NOW)
    assert b["appended"]
    c = store.append_assistant_message(pane, _QWEN_STORY_WRAPPED, source="qwen", now=NOW)
    assert not c["appended"] and c["skipped"] == "stale-representation"
    text = _read(a["path"])
    assert _sections(text, "assistant") == 2
    assert "bit wrote itself." in text
    assert text.count("The Cartographer of Lost Things") == 1


def test_qwen_genuinely_new_turn_still_appends(chatdir):
    """Anti-over-reach: the gate must never swallow a real later turn — including a SHORT one
    after a long story, and a reply that merely shares the story's subject."""
    pane = _pane(pane_id="qwennewturn1", runtime="qwen")
    store.append_assistant_message(pane, _QWEN_STORY_REJOINED, source="qwen", now=NOW)
    r = store.append_assistant_message(
        pane, "Yes — the middle bit wrote itself, and Iris was fun to write.",
        source="qwen", now=NOW)
    assert r["appended"]
    assert _sections(_read(r["path"]), "assistant") == 2


def test_qwen_foreign_text_at_a_collided_position_still_APPENDS(chatdir):
    """The 3b discipline survives the flip: a same-position candidate that shares no text with
    the stored body is NOT that turn — it appends as its own turn and never force-replaces
    (that is the failure this whole card's step 3b exists to catch)."""
    pane = _pane(pane_id="qwenforeign1", runtime="qwen")
    store.append_assistant_message(pane, "The archive story, told at length and in full.",
                                   source="qwen", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "Yeah, that one was a pleasure to write.",
                                       source="qwen", turn_pos=0, now=NOW)
    assert r["appended"]
    text = _read(r["path"])
    assert _sections(text, "assistant") == 2
    assert "The archive story, told at length and in full." in text


def test_qwen_arming_does_not_reach_any_other_source(chatdir):
    """One CLI, one row: an unarmed source still re-appends a re-wrapped body (that is the
    DEFAULT lane's documented behaviour — it flips only with its own card's evidence)."""
    pane = _pane(pane_id="wavefrontrewrap", runtime="wavefront")
    store.append_assistant_message(pane, _QWEN_STORY_REJOINED, source="wavefront", now=NOW)
    store.append_assistant_message(pane, "bit wrote itself.", source="wavefront", now=NOW)
    r = store.append_assistant_message(pane, _QWEN_STORY_WRAPPED, source="wavefront", now=NOW)
    assert r["appended"]
    assert _sections(_read(r["path"]), "assistant") == 3


def test_qwen_growth_pair_merges_even_when_the_position_drifts(chatdir):
    """Live pane ebcbaa5db9d6 (04:19:45 + 04:19:55): the sweep's position walk infers a block's
    turn from the file's queue of unanswered user turns, and with streaming turns a re-parse that
    drifts by a few characters can take the anchor slot. The growth pair then went to the append
    fork and left TWO adjacent assistant sections for ONE invocation — the shape AU pass 4
    blocked on. A candidate that extends the last stored body is that turn still growing whatever
    position was computed for it."""
    pane = _pane(pane_id="qwendrift0001", runtime="qwen")
    first = "I'll use nano_worm.py — nothing like that exists yet. Writing it now."
    grown = first + "\n\nCreated nano_worm.py (a tiny curses worm). Run it with the one-liner."
    store.append_assistant_message(pane, first, source="qwen", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, grown, source="qwen", turn_pos=7, now=NOW)  # drifted
    assert r["appended"] and r.get("replaced")
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1, text
    assert "one-liner" in text


def test_qwen_a_genuinely_new_turn_is_not_swallowed_by_the_growth_guard(chatdir):
    """Anti-over-reach: the guard needs the candidate to open with the WHOLE stored reply. A new
    turn (or a re-wrapped foreign one) still appends."""
    pane = _pane(pane_id="qwendrift0002", runtime="qwen")
    store.append_assistant_message(pane, "The archive story, told at length and in full.",
                                   source="qwen", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "Yeah, that one was a pleasure to write.",
                                       source="qwen", turn_pos=7, now=NOW)
    assert r["appended"] and not r.get("replaced")
    assert _sections(_read(r["path"]), "assistant") == 2


# ---- OPENCODE (validation nro 6, run 2026-07-26_0001) ---------------------------------------
#
# Live pane a2ce882a708c went red in BOTH shapes on the append-only lane: the streamed story
# stored as a 584-char partial beside its 2,344-char completion (step 3), and two re-wrapped
# slices of that completed story re-appended after LATER turns once a resize to 122x43 put it in
# scroll-back (steps 3b and 4). The module takes codex's decision — replace-on-grow + the
# scrolled-window overlap-merge — and arms the shared stale-representation gate.

_OC_STORY = (
    "Once, in a quiet coastal town called Waverly Hollow, there lived a lighthouse keeper named "
    "Ezra who had tended the same beacon for thirty-seven years. He knew every gull by name, "
    "every fog pattern like the back of his calloused hand, and every ship that passed carried "
    "a small piece of his attention out across the water.\n\n"
    "One autumn evening, as the sun bled copper into the sea, Ezra found a boy asleep in the "
    "lamp room. The child was no older than nine, wrapped in a salt-stained coat three sizes too "
    "large, clutching a wooden carving of a fish.\n\n"
    "So Ezra did what lighthouse keepers have done since the first tower was lit: he made room. "
    "He gave Pip the spare bunk, taught him to polish the brass, to read the weather, to keep "
    "the light. And if you sail past that coast on a clear night, you can still see it."
)


def test_opencode_delegates_to_the_grow_and_merge_lane(chatdir, monkeypatch):
    """One module, one row, no copy: opencode's decision IS codex's, reached by delegation."""
    entered = []
    monkeypatch.setattr(codex_store, "write_turn", _spy("codex", codex_store.write_turn, entered))
    r = store.append_assistant_message(_pane(runtime="opencode"), "Hi", source="opencode", now=NOW)
    assert r["appended"]
    assert entered == ["codex"]
    assert opencode_store.STALE_REPRESENTATION_GATE is True


def test_opencode_streamed_story_grows_into_ONE_section(chatdir):
    """Step 3, live: the 584-char partial at 05:39:02 and the complete 2,344-char turn at
    05:39:10 were ONE invocation and must leave ONE section."""
    pane = _pane(pane_id="opencodegrow", runtime="opencode")
    r = None
    for body in (_OC_STORY[:584], _OC_STORY):
        r = store.append_assistant_message(pane, body, source="opencode", turn_pos=0, now=NOW)
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1, text
    assert text.rstrip().endswith("you can still see it.")


def test_opencode_tier_b_forward_slide_merges_the_byte_complete_ending(chatdir):
    """Auditor live repro: Tier B must not pre-empt the exact downstream overlap merge.

    The settled OpenCode 1.18.18 window was 15,990 chars: its first 14,651 chars exactly joined
    the durable 31,722-char story's tail, then it carried the Coda/``fin.`` suffix.  That much
    overlap deliberately scores Tier B, but at the same turn position it is stronger evidence of
    FORWARD growth: merge the novel suffix into the one section instead of freezing mid-sentence.
    """
    pane = _pane(pane_id="opencodeforward", runtime="opencode")
    corpus = "".join(
        f"{i:05d}: The keeper trims the lamp and records this uniquely numbered watch.\n"
        for i in range(1000)
    )
    stored = corpus[:31722]
    overlap = stored[-14651:]
    coda = ("\nCoda\n" + ("The light completes its patient circuit over the water. " * 40))
    coda = coda[:1334] + "\nfin."
    settled_window = overlap + coda
    assert len(stored) == 31722
    assert len(overlap) == 14651
    assert len(settled_window) == 15990

    first = store.append_assistant_message(
        pane, stored, source="opencode", turn_pos=1, now=NOW,
    )
    assert first["appended"]
    chat_id = store.lookup_chat_id(pane)
    assert store._stale_representation_tier(chat_id, settled_window) == "B"
    assert codex_store._tail_overlap(stored, settled_window) == 14651

    final = store.append_assistant_message(
        pane, settled_window, source="opencode", turn_pos=1, now=NOW,
    )
    assert final["appended"] and final["replaced"] and final["mode"] == "replace"
    text = _read(final["path"])
    assert _sections(text, "assistant") == 1
    body = store._last_assistant_body(chat_id)
    assert body == stored + coda
    assert body.endswith("\nfin.")


def test_opencode_one_glyph_repaint_tear_still_reaches_the_settled_ending(chatdir):
    """Fresh rework live repro: one dropped glyph inside a long forward chain is repairable.

    The final 300x300 frame shared 6,944 exact bytes with the durable tail, then omitted the
    earlier capture's Markdown ``*`` and resynchronized for 38 bytes through ``The flame`` before
    continuing to ``— end —``. General fuzzy overlap remains Tier B; only one insertion/deletion
    with a 32-byte exact resync that reaches the stored tail is the forward merge shape.
    """
    pane = _pane(pane_id="opencodetornforward", runtime="opencode")
    head = "The opening watch begins.\n" * 30
    shared = "".join(f"{i:04d}: the lamp crosses the water in patient silence.\n" for i in range(160))
    stored_tail = shared + '*"For the one who comes next. The flame'
    stored = head + stored_tail
    settled = shared + '"For the one who comes next. The flame is not the light.\n\n— end —'
    assert codex_store._tail_overlap(stored, settled) == 0
    overlap = codex_store._forward_overlap(stored, settled)
    assert overlap == (len(head), len(shared) + len('"For the one who comes next. The flame'))

    first = store.append_assistant_message(
        pane, stored, source="opencode", turn_pos=1, now=NOW,
    )
    chat_id = store.lookup_chat_id(pane)
    assert first["appended"]
    assert store._stale_representation_tier(chat_id, settled) == "B"
    final = store.append_assistant_message(
        pane, settled, source="opencode", turn_pos=1, now=NOW,
    )
    assert final["appended"] and final["replaced"]
    assert store._last_assistant_body(chat_id) == head + settled
    assert store._last_assistant_body(chat_id).endswith("— end —")


def test_opencode_rewrapped_story_slice_never_re_appends_after_a_later_turn(chatdir):
    """Step 3b/4, live: with the story in scroll-back the resize re-parse offered a 1,292-char
    MIDDLE slice of it (05:42:18) and a 590-char slice (05:44:09) at later positions. The short
    turn between them must survive and the story must stay ONE section."""
    pane = _pane(pane_id="opencodestale", runtime="opencode")
    a = store.append_assistant_message(pane, _OC_STORY, source="opencode", turn_pos=0, now=NOW)
    assert a["appended"]
    b = store.append_assistant_message(pane, "Yes.", source="opencode", turn_pos=1, now=NOW)
    assert b["appended"]
    # a MIDDLE slice re-wrapped by the resize: it crosses a paragraph break, so folding the
    # newlines makes it a non-verbatim string the exact-hash and fragment gates both miss —
    # which is exactly why the live 1,292-char slice landed as a section of its own.
    slice_ = " ".join(_OC_STORY[200:700].split())
    c = store.append_assistant_message(pane, slice_, source="opencode", turn_pos=2, now=NOW)
    assert not c["appended"] and c["skipped"] == "stale-representation"
    text = _read(a["path"])
    assert _sections(text, "assistant") == 2
    assert "Yes." in text
    assert text.count("Once, in a quiet coastal town") == 1


def test_opencode_short_turn_after_a_long_one_still_lands(chatdir):
    """The other half of 3b: a genuinely NEW short turn is not staleness — it must append."""
    pane = _pane(pane_id="opencodeshort", runtime="opencode")
    store.append_assistant_message(pane, _OC_STORY, source="opencode", turn_pos=0, now=NOW)
    r = store.append_assistant_message(pane, "Yes — it was fun to write.", source="opencode",
                                       turn_pos=1, now=NOW)
    assert r["appended"]
    assert _sections(_read(r["path"]), "assistant") == 2


def test_opencode_same_text_replies_both_land(chatdir):
    """The hi x2 pin at the store level: two short replies at DIFFERENT positions are two
    turns — neither is contained in the other, so no containment gate touches them."""
    pane = _pane(pane_id="opencodehihi", runtime="opencode")
    a = store.append_assistant_message(pane, "Hi", source="opencode", turn_pos=0, now=NOW)
    b = store.append_assistant_message(pane, "Hey", source="opencode", turn_pos=1, now=NOW)
    assert a["appended"] and b["appended"]
    assert _sections(_read(a["path"]), "assistant") == 2


@pytest.mark.xfail(strict=True, reason=(
    "SHARED-GATE RESIDUAL, validation nro 6 (run 2026-07-26_0001) — reported, not fixed here: "
    "fixing it means changing shared containment behaviour, which a per-CLI card may not do. "
    "Live pane 1641a96a46d7 at 06:13: opencode answered the 3b prompt with `Yes.` while the "
    "6,237-char story above it contained `\"Yes.\"` as dialogue at offset 3,133, so gate 4's "
    "fragment ring convicted the genuine new turn and the conversation LOST a reply the pane "
    "had printed. Every source is exposed (the ring gate is unarmed-by-default shared code); "
    "Tier A's word-anchored arm is a second route for the armed ones. When a shared-gate card "
    "fixes this, this pin flips to XPASS — delete it then."))
def test_short_reply_quoted_inside_an_earlier_turn_is_dropped(chatdir):
    pane = _pane(pane_id="opencodeshortq", runtime="opencode")
    story = _OC_STORY + '\n\nThe keeper looked up. "Yes." he said, and the light turned.'
    a = store.append_assistant_message(pane, story, source="opencode", turn_pos=0, now=NOW)
    assert a["appended"]
    r = store.append_assistant_message(pane, "Yes.", source="opencode", turn_pos=1, now=NOW)
    assert r["appended"], r          # the DESIRED behaviour — currently red, hence the xfail
    assert _read(a["path"]).rstrip().endswith("Yes.")


def test_no_per_cli_module_overrides_the_shared_containment_gates(chatdir):
    """The keep-out this run restored: a per-CLI store module arms the staleness gate and
    nothing else — the containment floors stay shared, identical for every source."""
    for mod in (claude_store_grow, claude_store, kimi_store, codex_store, qwen_store,
                antigravity_store, opencode_store):
        assert not hasattr(mod, "SHORT_TURN_MIN_CHARS")
    code = [ln for ln in Path(store.__file__).read_text(encoding="utf-8").splitlines()
            if not ln.lstrip().startswith("#")]
    assert not any("SHORT_TURN_MIN_CHARS" in ln for ln in code)


def test_opencode_long_stale_slice_dies_at_the_gate(chatdir):
    """The arming's whole point: a 500-char re-wrapped slice of a stored turn is convicted."""
    pane = _pane(pane_id="opencodefloor2", runtime="opencode")
    a = store.append_assistant_message(pane, _OC_STORY, source="opencode", turn_pos=0, now=NOW)
    slice_ = " ".join(_OC_STORY[200:700].split())
    r = store.append_assistant_message(pane, slice_, source="opencode", turn_pos=1, now=NOW)
    assert not r["appended"] and r["skipped"] == "stale-representation"
    assert _sections(_read(a["path"]), "assistant") == 1


# ---- GROK: the SUPERSET case (validation nro 7, rework #1) ---------------------------------

def test_grok_superset_candidate_replaces_the_stored_fragment(chatdir):
    """Live 2026-07-26 (pane 715ffbd5f4de): a repaint frame carrying only the END of the story
    stored first (885 chars, its footer already painted), then the settled frame carried the whole
    15,934-char reply. The stored body is the candidate's TAIL, so neither the head-anchored
    growth guard nor the tail-overlap merge sees one turn — the complete reply landed beside the
    fragment. Containment settles it: everything stored appears verbatim inside the candidate."""
    pane = _pane(pane_id="groksuperset1", runtime="grok")
    store.append_user_message(pane, "tell a long story", now=NOW, from_sendbox=True)
    tail = "and that is how the lighthouse at Marrow Point kept every name it was ever given."
    store.append_assistant_message(pane, tail, source="grok", turn_pos=1, now=NOW)
    whole = ("They were wrong about the light. They were right about Elias. " + ("x" * 400) +
             " " + tail)
    r = store.append_assistant_message(pane, whole, source="grok", turn_pos=1, now=NOW)
    assert r.get("replaced") and r["mode"] == "replace"
    text = _read(r["path"])
    assert _sections(text, "assistant") == 1
    assert "They were wrong about the light." in text and tail in text


def test_grok_superset_rule_does_not_reach_another_source(chatdir):
    """One CLI, one row: the same shape on an unarmed source still appends (the DEFAULT lane's
    documented behaviour)."""
    pane = _pane(pane_id="wavefrontsuperset", runtime="wavefront")
    store.append_user_message(pane, "tell a long story", now=NOW, from_sendbox=True)
    tail = "and that is how the lighthouse kept every name it was ever given."
    store.append_assistant_message(pane, tail, source="wavefront", turn_pos=1, now=NOW)
    whole = "They were wrong about the light. " + ("x" * 400) + " " + tail
    r = store.append_assistant_message(pane, whole, source="wavefront", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("replaced")
    assert _sections(_read(r["path"]), "assistant") == 2


def test_grok_unrelated_new_turn_at_the_same_position_still_appends(chatdir):
    """The 3b discipline holds: a candidate that does NOT contain the stored body is a different
    turn — it appends, it never force-replaces."""
    pane = _pane(pane_id="grokdistinct1", runtime="grok")
    store.append_user_message(pane, "tell a long story", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "The first answer, complete and settled.",
                                   source="grok", turn_pos=1, now=NOW)
    r = store.append_assistant_message(pane, "A different answer with nothing in common at all.",
                                       source="grok", turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("replaced")
    assert _sections(_read(r["path"]), "assistant") == 2

"""test_claude_stale_representation.py — the append-fork STALENESS GATE (claude lane).

Authorization trail: validation nro 1 re-ran on run 2026-07-24_0007 and BLOCKED — the archive
sweep, parsing scroll-back/repaint windows while the operator scrolled the pane during the
tool-call sweep, APPENDED re-presented old assistant content as NEW turns: 66 sections where
~11 were genuine (the story duplicated across 31 sections, spinner/system-event chrome and
code-gutter bleed stored as prose, the final summary anchor-poisoned into two copies). The
operator lifted the structural seal for exactly four fixes (train card 2026-07-25_0001 §6):

  * FIX 1 (here): a staleness gate in the shared gate path of
    ``chat_history/store.py::append_assistant_message``, armed for the claude store module only
    (``STALE_REPRESENTATION_GATE`` — the no-``if source ==`` discipline of
    ``test_chat_store_per_cli`` holds). Two tiers, both scoped to turns in EARLIER buckets
    (before the latest user send), so short genuine replies and the current turn's grow path
    are untouched:
      - Tier A: whitespace-collapsed EQUALITY, or word-anchored containment (a verbatim
        fragment of an earlier turn, however small — the ring's ``norm[:4000]`` fragment gate
        cannot see past its truncation);
      - Tier B: shingle-overlap (char 8-grams of the alnum-collapsed text, coverage >= 0.60)
        against the FULL stored earlier corpus — catches torn/mangled re-wraps
        (``done~she went tot2025,cwhich``) no exact test can. Applies only to candidates
        >= 80 normalized chars.
  * The replay acceptance: EVERY assistant candidate of the 0007 evidence file
    (``tests/fixtures/chat/evidence_chat_20260724_222426_34b1b054.md``, md5
    2fed9e2a056d3e9eb92ea639c5c10d46) driven through the parse-lane chrome filter (FIX 2)
    plus the real store walk lands EXACTLY the 10 genuine turns; zero corrupt sections pass.
  * The two guard refinements the replay proves out (claude-lane fallout, small-fix rule):
    a genuinely NEW shorter turn at the grow anchor must APPEND (tier 1 only skips slices of
    the stored body), and a grow candidate torn on its first landing must still REPLACE
    (tier 2's text-compatibility learns the tolerant long-common-prefix shape).

Every artifact lives under pytest's tmp_path via a monkeypatched config.CHAT_HISTORY_DIR.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from observatory import config, claude_transcript
from chat_history import store

FIXTURE = (Path(__file__).resolve().parent / "fixtures" / "chat"
           / "evidence_chat_20260724_222426_34b1b054.md")
# The recorded chat log this replays is not shipped in the public tree.
_needs_evidence = pytest.mark.skipif(not FIXTURE.exists(),
                                     reason="the recorded chat log is not shipped")

# The ground-truth classification of the evidence corpus (verified against the run-0007
# notes and the file itself): 6 user + 60 assistant sections; exactly these 1-based section
# indices are GENUINE assistant turns. Everything else is a re-presentation, chrome, or a tear.
GENUINE = {2, 4, 6, 8, 10, 11, 13, 19, 55, 65}

NOW = datetime(2026, 7, 25, 12, 0, 0, tzinfo=timezone(timedelta(hours=3)))


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    return d


def _pane(pane_id="stalerep01a2", runtime="claude"):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 4242,
            "process_start_time": 1718524530.0, "created_at": 1718524530.0,
            "runtime": runtime, "command": runtime, "cwd": "/tmp/sandbox"}


def _read(path):
    return Path(path).read_text(encoding="utf-8")


def _sections(path):
    turns = []
    cur, buf = None, []
    for ln in _read(path).splitlines():
        m = store._SECTION_RE.match(ln)
        if m:
            if cur:
                turns.append((cur, "\n".join(buf).strip()))
            cur, buf = m.group(2), []
        elif cur:
            buf.append(ln)
    if cur:
        turns.append((cur, "\n".join(buf).strip()))
    return turns


_SECTION_M = re.compile(store._SECTION_RE.pattern, re.M)


def _split_evidence():
    """The evidence file as [(role, body)] in file order (frontmatter excluded)."""
    text = FIXTURE.read_text(encoding="utf-8")
    marks = list(_SECTION_M.finditer(text))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(2), text[m.end():end].strip("\n")))
    return out


def _parse_lane_filter(body: str) -> str:
    """The FIXED parse lane, replayed line-wise over a stored candidate body: the rows the
    claude parser drops as chrome/tears (FIX 2's three new families included) never reach
    the store. Mirrors the predicates ``claude_transcript.parse`` applies per content row."""
    out = []
    for ln in body.split("\n"):
        s = ln.strip()
        if s and (claude_transcript._DONE_RE.match(s)
                  or claude_transcript._is_status_or_summary(s)
                  or claude_transcript._is_tool_ui_or_torn(s)):
            continue
        out.append(ln)
    return "\n".join(out).strip("\n")


# ---- THE ACCEPTANCE REPLAY (train card 2026-07-25_0001 §6, FIX 1 acceptance test) --------

@_needs_evidence
def test_evidence_replay_lands_exactly_the_genuine_turns(chatdir):
    """Replay ALL 60 assistant candidates of the 0007 evidence file — in file order, user
    turns interleaved as send-box sends — through the parse-lane chrome filter and the REAL
    store (``sync_messages``, the sweep's own entry point). EXACTLY the 10 genuine assistant
    turns survive; zero corrupt sections pass; the grown final summary lands as ONE section
    (the torn first landing replaced by its completion, not duplicated beside it)."""
    pane = _pane()
    chat_id = None
    for role, body in _split_evidence():
        if role == "user":
            r = store.append_user_message(pane, body, now=NOW, from_sendbox=True)
            chat_id = r["chat_id"]
            continue
        filtered = _parse_lane_filter(body)
        if not filtered.strip():
            continue                      # the parse lane now drops the whole block (chrome)
        r = store.sync_messages(pane, ["● assistant", *filtered.split("\n"), ""],
                                source="claude", now=NOW)
        chat_id = r.get("chat_id") or chat_id
    turns = _sections(store._resolve_path(chat_id))
    users = [b for role, b in turns if role == "user"]
    assistants = [b for role, b in turns if role == "assistant"]
    # 6 user turns, single-source, in order — untouched by the gate.
    assert [u[:12] for u in users] == ["hi", "hi", "tell a long ", "was that sto",
                                       "make a small", "safely test "]
    # EXACTLY the genuine turns: greetings x2, the story ONCE, the short reply, the worm
    # prose x2, the sweep intro, "Continuing.", "Skill ran fine…", the final summary ONCE.
    assert len(assistants) == 10, f"expected 10 genuine assistant turns, got {len(assistants)}"
    joined = "\n\n".join(assistants)
    # The story lands exactly once, complete (head AND tail present in one body).
    story = [b for b in assistants if "The Weight of Small Corrections" in b]
    assert len(story) == 1 and "The moon came up at 21:44." in story[0]
    assert sum(b.count("Ilse") for b in assistants) == story[0].count("Ilse")
    # The genuine short/summary turns all present.
    assert any(b.startswith("Hey! What are we working on?") for b in assistants)
    assert any(b.startswith("Hey — still here.") for b in assistants)
    assert any(b.startswith("Yes — the ending arrived") for b in assistants)
    assert any(b.startswith("little_worm.py") for b in assistants)
    assert any(b.startswith("Monitor and background Bash both fired correctly.") for b in assistants)
    assert any(b.startswith("Skill ran fine") for b in assistants)
    # The final summary: ONE section, and it is the COMPLETE (grown) rendering.
    summary = [b for b in assistants if b.startswith("All confined to ~/agent_observatory_v1")]
    assert len(summary) == 1 and "Sources:" in summary[0]
    # ZERO corrupt content anywhere: no spinner, no system-event chrome, no gutter bleed,
    # no torn garbage, no duplicated story fragments.
    assert "example-mcp-vault" not in joined
    assert "stream ended" not in joined and "exit code" not in joined
    assert "MIN_TICK_MS" not in joined and "+81 lines" not in joined
    assert not any(b.strip() in ("Exp", "Rea") for b in assistants)
    assert not any("nythote" in b or "tot2025,cwhich" in b or "drow s" in b for b in assistants)
    # No empty sections anywhere.
    assert all(b.strip() for _role, b in turns)


# ---- Tier A: whitespace-collapsed equality + verbatim containment -------------------------

def test_tier_a_rewrapped_representation_skips(chatdir):
    """Tier A equality: a scroll-back re-presentation of an EARLIER turn, re-wrapped so the
    exact-hash gate misses it, is skipped ``stale-representation`` — never appended."""
    pane = _pane()
    store.append_user_message(pane, "first", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "line one of the reply\nline two of the reply",
                                   source="claude", turn_pos=1, now=NOW)
    store.append_user_message(pane, "second", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(pane, "line one of the reply line two of the reply",
                                       source="claude", turn_pos=2, now=NOW)
    assert r["skipped"] == "stale-representation" and not r["appended"]
    assert len([t for t in _sections(store._resolve_path(r["chat_id"]))
                if t[0] == "assistant"]) == 1


def test_tier_a_verbatim_fragment_beyond_the_ring_skips(chatdir):
    """Tier A containment: a small VERBATIM fragment torn from deep inside an earlier long
    turn (past the ring's 4000-char window, so the fragment gate is blind) is skipped —
      the ``it 20:36, and she closed the laptop.`` class."""
    pane = _pane()
    long_turn = "".join(f"chapter sentence {i:03d} of a very long reply the model wrote.\n"
                        for i in range(120))                      # ~5700 chars > 4000
    store.append_user_message(pane, "first", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, long_turn, source="claude", turn_pos=1, now=NOW)
    store.append_user_message(pane, "second", now=NOW, from_sendbox=True)
    frag = "chapter sentence 090 of a very long reply the model wrote."     # from the tail
    assert frag not in long_turn[:4000]                                    # the ring is blind
    r = store.append_assistant_message(pane, frag, source="claude", turn_pos=2, now=NOW)
    assert r["skipped"] == "stale-representation" and not r["appended"]


def test_tier_a_two_char_genuine_replies_survive(chatdir):
    """The containment tier never looks at candidates shorter than 3 normalized chars:
    a genuine two-letter reply ("No") appends. (The earlier turn deliberately carries no
    "No" substring, so the PRE-EXISTING ring fragment gate is not what saves it.)"""
    pane = _pane()
    store.append_user_message(pane, "first", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "Everyone saw the change immediately.",
                                   source="claude", turn_pos=1, now=NOW)
    store.append_user_message(pane, "did anyone miss it?", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(pane, "No", source="claude", turn_pos=2, now=NOW)
    assert r["appended"]


# ---- Tier B: shingle-overlap vs the full earlier corpus ------------------------------------

def test_tier_b_mangled_rewrap_skips(chatdir):
    """Tier B: a >=80-char candidate whose char-8-gram shingles substantially overlap an
    earlier stored turn — a torn, char-dropped re-wrap (``T e moon do s not``) that defeats
    both exact tests — is skipped ``stale-representation``."""
    pane = _pane()
    story = ("The moon does not rise at the same minute on the same date in consecutive "
             "years. It does not come close. The lunar month and the solar year are "
             "irrational neighbors; they do not repeat until nineteen years have passed.\n") * 6
    mangled = list(story)
    for i in range(40, len(mangled), 97):
        mangled[i] = " "                          # the evidence's letter->space char drops
    mangled = "".join(mangled)
    assert mangled != story and " ".join(mangled.split()) != " ".join(story.split())
    store.append_user_message(pane, "first", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, story, source="claude", turn_pos=1, now=NOW)
    store.append_user_message(pane, "second", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(pane, mangled, source="claude", turn_pos=2, now=NOW)
    assert r["skipped"] == "stale-representation" and not r["appended"]


def test_tier_b_genuine_new_turn_with_shared_vocabulary_appends(chatdir):
    """The false-positive pin (AU: the genuine-repeat family): a NEW turn that shares topic
    and vocabulary with an earlier one but is not a re-presentation of it MUST append —
    coverage is far below the 0.60 bar."""
    pane = _pane()
    first = ("The tide tables for Terschelling were printed in Amsterdam each November. "
             "Ilse checked the moonrise column against the almanac, one line per year, "
             "and found the three-minute error everyone else had copied for decades.\n") * 4
    second = ("For the second volume she moved to the harbour registers: high-water marks "
              "from the ferry logs, tide predictions clipped from the newspaper, and the "
              "harbormaster's own corrections pencilled in the margins of the ledger.") 
    store.append_user_message(pane, "first", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, first, source="claude", turn_pos=1, now=NOW)
    store.append_user_message(pane, "second", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(pane, second, source="claude", turn_pos=2, now=NOW)
    assert r["appended"]


def test_short_candidate_below_tier_b_floor_appends(chatdir):
    """The 80-char guardrail: Tier B never fires on short candidates — a brief genuine reply
    that happens to share a phrase with an earlier turn is untouched."""
    pane = _pane()
    store.append_user_message(pane, "first", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "The ending arrived before I planned it, slowly.",
                                   source="claude", turn_pos=1, now=NOW)
    store.append_user_message(pane, "was that fun?", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(pane, "Yes — the ending arrived before I planned it.",
                                       source="claude", turn_pos=2, now=NOW)
    assert r["appended"]


# ---- Bucket scoping: the current turn's grow path is untouched -----------------------------

def test_current_bucket_is_never_a_staleness_target(chatdir):
    """Guardrail: the gate matches EARLIER buckets only. A re-wrapped variant of the CURRENT
    (still-growing) turn is the grow path's own business — the gate does not fire, the
    same-position replace mechanics handle it, and the turn stays ONE section."""
    pane = _pane()
    store.append_user_message(pane, "tell a story", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "line one\nline two", source="claude", turn_pos=1, now=NOW)
    r = store.append_assistant_message(pane, "line one line two, continued and grown",
                                       source="claude", turn_pos=1, now=NOW)
    assert r.get("replaced") and r["mode"] == "replace"
    assert len([t for t in _sections(store._resolve_path(r["chat_id"]))
                if t[0] == "assistant"]) == 1


def test_other_clis_are_not_armed(chatdir):
    """Shared-code discipline: the gate arms through each CLI's own store module, only with its
    own validation card's evidence. codex ARMED it in run 2026-07-25_0005 (validation nro 4, live
    evidence: a stale 1027-char re-parse of the story's tail re-appended 2.5 min after the turn
    completed), so its re-wrapped re-presentation now dies at the tiers exactly like claude's and
    kimi's (run 2026-07-25_0002). The DEFAULT append lane (wavefront & co — grok left it in
    run 2026-07-26_0002 and hermes on the ingress card) keeps its exact pre-gate behavior:
    a re-wrapped re-presentation appends, never a ``stale-representation`` skip."""
    pane = _pane(pane_id="stalerep03cod", runtime="codex")
    store.append_user_message(pane, "first", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "line one of the reply\nline two of the reply",
                                   source="codex", turn_pos=1, now=NOW)
    store.append_user_message(pane, "second", now=NOW, from_sendbox=True)
    r = store.append_assistant_message(pane, "line one of the reply line two of the reply",
                                       source="codex", turn_pos=2, now=NOW)
    assert r.get("skipped") == "stale-representation" and not r.get("appended")
    unarmed = _pane(pane_id="stalerep03wav", runtime="wavefront")
    store.append_user_message(unarmed, "first", now=NOW, from_sendbox=True)
    store.append_assistant_message(unarmed, "line one of the reply\nline two of the reply",
                                   source="wavefront", turn_pos=1, now=NOW)
    store.append_user_message(unarmed, "second", now=NOW, from_sendbox=True)
    rg = store.append_assistant_message(unarmed, "line one of the reply line two of the reply",
                                        source="wavefront", turn_pos=2, now=NOW)
    assert rg["appended"] and rg.get("skipped") is None
    kimi = _pane(pane_id="stalerep04kim", runtime="kimi")
    store.append_user_message(kimi, "first", now=NOW, from_sendbox=True)
    store.append_assistant_message(kimi, "line one of the reply\nline two of the reply",
                                   source="kimi", turn_pos=1, now=NOW)
    r2 = store.append_assistant_message(kimi, "line one of the reply line two of the reply",
                                        source="kimi", turn_pos=1, now=NOW)
    assert r2.get("skipped") == "stale-representation" and not r2.get("appended")


# ---- The guard refinements the replay proves out (claude-lane fallout) ---------------------

def test_genuine_new_shorter_turn_at_the_anchor_appends(chatdir):
    """Tier-1 refinement (the #19 class, live-proven by the replay): a genuinely NEW turn
    that is SHORTER than the turn at the grow anchor — claude emits several prose blocks per
    answer, and a later one can be shorter — is NOT a stale slice: it APPENDS. Only slices
    of the stored body itself may skip."""
    pane = _pane()
    store.append_user_message(pane, "test everything", now=NOW, from_sendbox=True)
    store.append_assistant_message(
        pane, "Good — a scoped tool-exercise run. I'll do everything inside the sandbox "
              "first, then report back with the results.", source="claude", turn_pos=1, now=NOW)
    r = store.append_assistant_message(pane, "Monitor and background Bash both fired "
                                             "correctly. Continuing.", source="claude",
                                       turn_pos=1, now=NOW)
    assert r["appended"] and not r.get("replaced")
    assert len([t for t in _sections(store._resolve_path(r["chat_id"]))
                if t[0] == "assistant"]) == 2


def test_torn_slice_at_the_anchor_still_skips(chatdir):
    """The run-0003 pin holds: a shorter candidate that IS a slice of the stored body —
      contained, sharing its head, or substantially overlapping it — is a stale re-parse and
    is skipped, never appended beside the turn it tears."""
    pane = _pane()
    body = "".join(f"story line {i:03d} of the tale the model spun out\n" for i in range(200))
    store.append_user_message(pane, "tell a story", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, body, source="claude", turn_pos=1, now=NOW)
    mid = body[5000:7000]                                       # contained slice (ring-blind)
    r = store.append_assistant_message(pane, mid, source="claude", turn_pos=1, now=NOW)
    # skipped either by the new gate's containment arm or the guard's tier 1 — never appended
    assert r["skipped"] in ("stale-reparse", "stale-representation") and not r["appended"]
    glued = body[:1500] + "\n" + body[5000:6000]                # head glue + future text
    r2 = store.append_assistant_message(pane, glued, source="claude", turn_pos=1, now=NOW)
    assert r2["skipped"] in ("stale-reparse", "stale-representation") and not r2["appended"]
    assert len([t for t in _sections(store._resolve_path(r2["chat_id"]))
                if t[0] == "assistant"]) == 1


def test_torn_first_landing_still_grows_to_one_section(chatdir):
    """Tier-2 tolerant prefix (the #65->#66 class): a streaming turn whose FIRST landing was
    torn mid-row (the prefix holds, the tail cell is truncated) is NOT prefix-compatible in
    the strict sense — but it IS the same turn: a long common prefix covering most of the
    stored body makes it text-compatible, so the completion REPLACES instead of appending a
    second copy."""
    pane = _pane()
    head = "The results table, as rendered:\n" + "\n".join(
        f"| row {i:02d} | value {i:02d} | settled |" for i in range(120)) + "\n"
    torn = head + "| NotebookE            |                     |"          # mid-row landing
    full = head + "| NotebookEdit         | inserted a markdown cell |\nAll settled."
    store.append_user_message(pane, "report", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, torn, source="claude", turn_pos=1, now=NOW)
    r = store.append_assistant_message(pane, full, source="claude", turn_pos=1, now=NOW)
    assert r.get("replaced"), "the torn landing's completion must replace, not append"
    turns = [t for t in _sections(store._resolve_path(r["chat_id"])) if t[0] == "assistant"]
    assert len(turns) == 1 and "All settled." in turns[0][1]


# ---- Current-bucket re-presentations (live fallout, rework #2 on train 2026-07-25_0001) --
# After a store reseed (instance restart), the sweep re-parsed the pane's screen and appended
# RE-PRESENTATIONS of the CURRENT bucket's own turns: the summary re-lined (#18, ws-equal) and
# de-spaced mid-repaint (#19, dropped chars) — byte-different, so gates 5/6 missed, and the
# earlier-bucket scoping left the current bucket undefended. The grow path must STILL be
# untouchable: it is protected by a growth-shaped exemption (text-compatibility with the LAST
# stored body, including the torn-landing tolerant prefix), not by bucket blindness.

def test_current_bucket_rewrapped_sibling_skips(chatdir):
    """A re-lined (whitespace-only difference) re-presentation of a SIBLING turn in the current
    bucket — the live #18 case — is skipped, not appended as a new section."""
    pane = _pane()
    store.append_user_message(pane, "test everything", now=NOW, from_sendbox=True)
    notice = ("Fable 5's safeguards flagged this message. Our intentionally broad safeguards "
              "allow us to deliver more capabilities faster, but can sometimes flag legitimate "
              "coding, cybersecurity, and biology tasks. Switched to Opus 5.")
    store.append_assistant_message(pane, notice, source="claude", turn_pos=1, now=NOW)
    store.append_assistant_message(pane, "All tool calls tested successfully.\n\n" + "row\n" * 40,
                                   source="claude", turn_pos=1, now=NOW)
    rewrapped = ("Fable 5's safeguards flagged this message. Our intentionally broad\n"
                 "safeguards allow us to deliver more capabilities faster, but can sometimes\n"
                 "flag legitimate coding, cybersecurity, and biology tasks. Switched to Opus 5.")
    r = store.append_assistant_message(pane, rewrapped, source="claude", turn_pos=1, now=NOW)
    assert r["skipped"] == "stale-representation" and not r["appended"]
    assert len([t for t in _sections(store._resolve_path(r["chat_id"]))
                if t[0] == "assistant"]) == 2


def test_current_bucket_despaced_representation_skips(chatdir):
    """A de-spaced, char-dropped re-presentation of the LAST turn (a torn repaint frame — the
    live #19 case): ws/alnum equality both miss, but the shingle overlap with its own bucket's
    turn is overwhelming — skipped by Tier B."""
    pane = _pane()
    store.append_user_message(pane, "test everything", now=NOW, from_sendbox=True)
    summary = ("All tool calls tested successfully, with every write and the one destructive "
               "call confined to a tool_test/ scratch directory I created and then removed. "
               "The sandbox is back to exactly its prior contents, untouched and intact.\n") * 3
    store.append_assistant_message(pane, summary, source="claude", turn_pos=1, now=NOW)
    despaced = summary.replace("the one destructive", "theone destructive") \
                      .replace("prior contents, untouched", "prior contents, untouhed")
    assert despaced != summary and " ".join(despaced.split()) != " ".join(summary.split())
    r = store.append_assistant_message(pane, despaced, source="claude", turn_pos=1, now=NOW)
    assert r["skipped"] == "stale-representation" and not r["appended"]
    assert len([t for t in _sections(store._resolve_path(r["chat_id"]))
                if t[0] == "assistant"]) == 1


def test_long_growth_in_current_bucket_still_replaces(chatdir):
    """The grow path under the full-corpus tiers: a long streaming turn whose every partial is
    >80 chars and >60%% overlapping its own earlier state must STILL grow to ONE section —
    the growth-shaped exemption is what keeps Tier B from eating the stream."""
    pane = _pane()
    store.append_user_message(pane, "tell a long story", now=NOW, from_sendbox=True)
    text = ""
    for i in range(12):
        text += f"chapter {i:02d} of the tale unspools further, sentence after sentence.\n"
        r = store.append_assistant_message(pane, text, source="claude", turn_pos=1, now=NOW)
        assert r["appended"], f"growth partial {i} must land, got {r}"
    assert len([t for t in _sections(store._resolve_path(r["chat_id"]))
                if t[0] == "assistant"]) == 1


def test_genuine_new_turn_in_current_bucket_still_appends(chatdir):
    """…and a genuinely NEW turn in the same bucket (no user send between) is not growth-shaped
    and not a re-presentation: it appends, exactly the live `Read + Edit on the probe file:`
    class that proved the tier-1 refinement."""
    pane = _pane()
    store.append_user_message(pane, "test everything", now=NOW, from_sendbox=True)
    store.append_assistant_message(pane, "Testing my tools with all writes confined to a "
                                         "tool_test/ scratch directory. First the setup.",
                                   source="claude", turn_pos=1, now=NOW)
    r = store.append_assistant_message(pane, "Read + Edit on the probe file:",
                                       source="claude", turn_pos=1, now=NOW)
    assert r["appended"]

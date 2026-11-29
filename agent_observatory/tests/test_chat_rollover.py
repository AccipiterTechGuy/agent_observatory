"""Item 10 — the chat-history ROLLOVER, and the four surfaces it is allowed to break.

The defect it closes: ``_APPEND_SIZE_CAP`` was a dead end. A chat AT the cap refused every
further append on both paths, and on the assistant path that refusal is not a wait — the reply is
re-offered only until ptyd's 2 MiB ring evicts it, so a capped chat lost assistant replies
PERMANENTLY and SILENTLY, on a timer set by pane throughput.

The design (``docs/todo/CHAT_HISTORY_ROLLOVER_DESIGN.md``) names four surfaces the roll touches,
each of which has already produced a real defect on this campaign, and this file is organised by
them rather than by function:

  A. CHAT IDENTITY      — a rolled chat is the same conversation to every reader.
  B. REGISTRY MAPPING   — pane/session -> chat survives the roll.
  C. DEDUP RESEED       — the boundary neither re-emits nor drops turns, from a warm cache and
                          from a cold one, and they must agree.
  D. TURN ORDERING      — including the ``pos_base`` alignment in ``sync_messages``.

Every guarantee here is written so that BREAKING IT NAMES ITSELF. The campaign's most expensive
certification failure was a test that only proved the happy path, and the second most expensive
was a test that asserted through a layer which flattened the difference — so the assertions below
read the durable files and the store's own seeds, not a convenience view over them.
"""
from __future__ import annotations

import hashlib
import importlib
import sys
from pathlib import Path

import pytest

from datetime import timedelta

from observatory import config

ids = importlib.import_module("chat_history.ids")
ingress = importlib.import_module("chat_history.ingress")
store = importlib.import_module("chat_history.store")
timekeeper = importlib.import_module("chat_history.timekeeper")


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_DIRECT_TERMINAL_KINDS", ("*",))
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_ENABLED", True)
    store._DEDUP_CACHE.clear()
    yield d
    store._DEDUP_CACHE.clear()


def _pane(n=1, pid=4242):
    return {"pane_id": f"roll{n}", "addr": f"roll{n}", "agent_kind": "claude",
            "runtime": "claude", "pid": pid, "created_at": 900.0 + n}


#: A cap with room to write the fixture conversations into.
_ROOMY = 1024 * 1024


def _at_the_cap(chat_id, monkeypatch):
    """Put ``chat_id`` AT the cap by moving the cap down to the file's current size.

    Deliberately NOT by padding the file. Padding is appended after the last section heading, so
    it lands inside that turn's BODY — which changes the text of a durable turn, and every
    assertion about dedup, ordering and preservation would then be measuring the padding. Moving
    the cap reproduces the real condition (``size >= cap``) against a byte-exact transcript."""
    size = store._find_chat_file(chat_id).stat().st_size
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", size)
    return size


def _texts(chat_id):
    rec = store.read_chat(chat_id)
    return [(t["role"], t["text"]) for t in (rec or {}).get("turns_detail", [])]


def _seed_a_conversation(pane, *, seqs=True):
    """Two user turns and two replies through the real doors — the shape every surface below
    reasons about, written by the functions production calls."""
    for i, (u, a) in enumerate(((("first question"), ("first reply")),
                                (("second question"), ("second reply"))), start=1):
        store.append_user_message(pane, u, source=ingress.SENDBOX,
                                  input_seq=i if seqs else None,
                                  session_started_at=1700000000.0)
        store.append_assistant_message(pane, a, source="claude", turn_pos=i)


# ============================================================================
# 0. THE ROLL ITSELF — design 3.5.1
# ============================================================================

def test_a_chat_at_the_cap_ROLLS_and_the_turn_lands_in_the_new_segment(chatdir, monkeypatch):
    """The whole item in one assertion: the turn the cap used to eat is on disk.

    Also the two links and the closed segment's byte-for-byte preservation — the old file must
    change in EXACTLY one place, its ``rolled_to`` header, because a roll that rewrote a durable
    turn would be a deletion class dressed as a fix."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(1)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    before = store._find_chat_file(old).read_text(encoding="utf-8")
    _at_the_cap(old, monkeypatch)

    out = store.append_assistant_message(pane, "the reply that did not fit",
                                         source="claude", turn_pos=3)
    assert out["appended"] is True, "the reply is STORED — this is the defect closing"
    new = out["chat_id"]
    assert new != old and ids.is_valid_id(new)
    assert _texts(new) == [("assistant", "the reply that did not fit")]

    # the two links, both directions
    assert store._frontmatter_head(old)["rolled_to"] == new
    assert store._frontmatter_head(new)["rolled_from"] == old
    # the closed segment: identical except its new header line
    after = store._find_chat_file(old).read_text(encoding="utf-8")
    assert after != before, "the rolled_to header really was written"
    assert after.replace(f"rolled_to: {new}\n", "") == before, (
        "and NOTHING else in the closed segment changed — not a byte of a durable turn")
    assert _texts(old) == [("user", "first question"), ("assistant", "first reply"),
                           ("user", "second question"), ("assistant", "second reply")], (
        "the closed segment still reads back as the conversation it held")


def test_the_carry_window_is_ptyds_ring_and_a_test_says_so(chatdir):
    """The coupling design 3.3 asked not to be discovered later.

    The window exists to cover exactly what the pane can still RE-OFFER, and that is ptyd's ring.
    A comment cannot enforce that; this can. Driven against ptyd's real constant, imported the way
    the existing ring-bound test imports it.

    EQUALITY IS HALF THE CLAIM AND THE WEAKER HALF — see the test below, which is the one that
    would have caught the defect this pair originally shipped with. Two constants can be equal
    while counting different things."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))
    from ptyd.session import DEFAULT_RING_BYTES
    assert store._ROLL_CARRY_BYTES == DEFAULT_RING_BYTES, (
        "ptyd's ring moved and the carry window did not. The window's whole justification is "
        "'it covers anything the pane can still re-offer' — grow it with the ring or the "
        "boundary starts duplicating turns the sweep re-presents from the older part of the ring")


def test_the_carry_is_spent_in_PANE_bytes_not_in_stored_markdown_bytes(chatdir, monkeypatch):
    """THE DEFECT THE EQUALITY TEST ABOVE COULD NOT SEE, and it shipped once.

    The window is a claim about what the PANE can still re-offer, but the carry was cut out of the
    .md by a raw byte tail — and the two serializations are not the same size. On disk each turn
    also carries a ``## <timestamp> - <role>`` heading and two blank lines (~54 bytes); in the
    marker stream the sweep re-offers it, only ``● assistant\n`` (~13). On a dense short-turn
    transcript that is close to a 4x inflation, so a 2 MiB MARKDOWN tail covered barely a quarter
    of the 2 MiB PANE tail, and every turn in the gap was one the pane could still offer while the
    new segment had forgotten it: re-offered, re-appended, duplicated across the chain.

    Measured on the real constants when it was found: a valid 8,388,921-byte transcript of 137,519
    seven-byte replies, where reply ``m018eb1`` sat 815,442 pane bytes from the end (well inside
    the ring) but 2,162,694 markdown bytes from the end (outside the window).

    Scaled here so it costs the suite milliseconds instead of seconds — the RATIO is what the bug
    lives in, not the absolute size, and the ratio is reproduced exactly. The end-to-end version on
    the shipped constants is `scripts/rollover_corpus_sweep.py --dense`."""
    cap, carry = 200 * 1024, 64 * 1024
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", cap)
    monkeypatch.setattr(store, "_ROLL_CARRY_BYTES", carry)
    pane = _pane(19)
    old = store.chat_for_pane(pane)["chat_id"]
    path = store._find_chat_file(old)
    header = path.read_text(encoding="utf-8")
    texts = [f"m{i:06x}" for i in range(4000)]
    section = "## 2026-08-12 15:00:00 Europe/Athens - assistant\n\n{}\n\n"
    store._atomic_write_text(path, header + "".join(section.format(t) for t in texts))
    assert path.stat().st_size >= cap, "the fixture must really be at the cap"

    # The candidate: the DEEPEST turn still inside the pane window. Deepest on purpose — the first
    # version of this test took the shallowest turn past the markdown edge, which lands one turn
    # outside it, and the straddle rule then carried it anyway: the test passed with the defect
    # deliberately reinstated. The gap has to be wide enough that no off-by-one can close it, so
    # the candidate is at the far end of the pane window and the assertion below states the
    # margin rather than assuming it.
    pane_suffix = md_suffix = 0
    candidate = cand_pane = cand_md = None
    for t in reversed(texts):
        step_pane = len(f"{store._MARK_ASST}\n{t}\n\n".encode())
        if pane_suffix + step_pane > carry:
            break
        pane_suffix += step_pane
        md_suffix += len(section.format(t).encode())
        candidate, cand_pane, cand_md = t, pane_suffix, md_suffix
    assert candidate, "the fixture failed to produce a turn in the gap"
    assert cand_md > 2 * carry > cand_pane, (
        f"no gap worth testing: pane={cand_pane} carry={carry} markdown={cand_md} — the two "
        "serializations have to disagree by more than a rounding error or this proves nothing")
    pane_suffix, md_suffix = cand_pane, cand_md

    digest = hashlib.sha1(candidate.encode()).hexdigest()
    assert digest in store._seed_assistant(old)["hashes"], "control: the OLD chat knows it"

    new = store.append_assistant_message(pane, "the boundary reply", source="claude",
                                         turn_pos=0)["chat_id"]
    assert new != old, "the fixture must actually roll"
    assert digest in store._seed_assistant(new)["hashes"], (
        f"the rolled segment forgot {candidate!r}, a reply {pane_suffix} PANE bytes from the end "
        f"of a {carry}-byte window — it is only {md_suffix} MARKDOWN bytes back, which is the "
        "number the carry was wrongly spending. The pane can still offer this turn and the new "
        "segment no longer knows it")
    # …and the consequence the seed exists to prevent, driven rather than inferred.
    again = store.append_assistant_message(pane, candidate, source="claude", turn_pos=0)
    assert again["appended"] is False and again["skipped"] == "duplicate", again
    occurrences = sum(1 for cid in (old, new)
                      for t in store.read_chat(cid)["turns_detail"] if t["text"] == candidate)
    assert occurrences == 1, f"{occurrences} copies of one reply across the chain"


def test_a_turn_STRADDLING_the_window_edge_is_carried_not_dropped(chatdir, monkeypatch):
    """Which side of the boundary a partly-visible turn falls on is a decision, so it is pinned.

    A turn whose tail is in the ring and whose head is not can still be re-offered (the pane shows
    what it has), so forgetting it is the direction that duplicates. Remembering one turn too many
    costs one hash."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(20)
    old = store.chat_for_pane(pane)["chat_id"]
    store.append_assistant_message(pane, "the straddling reply", source="claude", turn_pos=0)
    store.append_assistant_message(pane, "the newest reply", source="claude", turn_pos=0)
    # A budget that the newest turn alone very nearly exhausts, so the one before it straddles.
    monkeypatch.setattr(store, "_ROLL_CARRY_BYTES",
                        store._pane_bytes({"role": "assistant", "text": "the newest reply"}) + 1)
    _at_the_cap(old, monkeypatch)
    new = store.append_assistant_message(pane, "post-roll", source="claude",
                                         turn_pos=0)["chat_id"]
    carried, _own = store._chain_turns(new)
    assert [t["text"] for t in carried] == ["the straddling reply", "the newest reply"], (
        "the turn that straddles the window edge must be kept: the pane can still show it, so "
        "dropping it is the direction that re-appends")


# ============================================================================
# A. CHAT IDENTITY — a rolled chat is the same conversation to every reader
# ============================================================================

def test_IDENTITY_the_new_segment_carries_the_conversations_own_facts(chatdir, monkeypatch):
    """REVERT-PROBE TARGET: ``_ROLL_CARRIED_KEYS``.

    Name, session instance and send-box provenance describe the CONVERSATION, not the file. Drop
    them and the operator's named chat becomes an unnamed stranger halfway through, the seqs in
    the new segment have no session instance to match against — the one state the seq contract
    says must not exist — and ``sendbox_seen`` flips, which re-routes the live view.

    ``created_at`` is deliberately NOT carried: it is the segment's own."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(2)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    store.set_chat_name(old, "Kalmari")
    assert store.sendbox_seen(old) is True
    _at_the_cap(old, monkeypatch)

    later = timekeeper.now_local() + timedelta(days=1)
    new = store.append_user_message(pane, "after the roll", source=ingress.SENDBOX, input_seq=9,
                                    session_started_at=1700000000.0, now=later)["chat_id"]
    assert new != old
    fm = store._frontmatter_head(new)
    assert fm.get("name") == "Kalmari", "the operator's name follows the conversation"
    assert fm.get("session_started_at") == "1700000000.0", (
        "the new segment's seqs belong to the SAME ptyd session instance")
    assert fm.get("sendbox"), "the composer drove this conversation and still has"
    assert store.sendbox_seen(new) is True
    assert fm["created_at"] == timekeeper.now_local_iso(later), (
        "but the SEGMENT's own creation stamp is its own — created_at describes the FILE, and "
        "carrying it would make every segment claim the conversation's original birthday")
    assert fm["created_at"] != store._frontmatter_head(old)["created_at"]
    # the name is mirrored onto the filename too, so the file browser keeps the chain adjacent
    assert store._find_chat_file(new).name.startswith("kalmari_")


def test_IDENTITY_every_reader_resolves_the_pane_to_the_ACTIVE_segment(chatdir, monkeypatch):
    """The reader-facing half of identity: after the roll, the read-only lookups the live view and
    the panels use must answer the NEW segment — otherwise the operator watches a file that has
    stopped growing while the conversation continues somewhere they cannot see."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(3)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    new = store.append_assistant_message(pane, "post-roll", source="claude",
                                         turn_pos=3)["chat_id"]

    assert store.lookup_chat_id(pane) == new, "the read-only (never-minting) lookup"
    assert store.chat_for_pane(pane)["chat_id"] == new, "and the resolving one"
    assert store.pane_id_for_chat(new) == "roll3"
    assert store.chat_stat(new) is not None
    # the OLD segment stays readable — it is a closed chat, not a deleted one
    assert store.read_chat(old)["turns"] == 4


def test_IDENTITY_the_chain_is_VISIBLE_in_the_metadata_every_reader_gets(chatdir, monkeypatch):
    """Design A1. The stitched transcript view is a follow-up — but a rolled segment that does not
    SAY it continues something else reads as a conversation that began mid-sentence, and the
    earlier half looks like an unrelated chat that happens to sit above it in the History list.

    Asserted on BOTH reader surfaces (`list_chats` rows and `read_chat`), because they build their
    metadata through the same `_meta_from_text` and a fix applied to only one of them would leave
    the panel and the preview disagreeing."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(4)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    new = store.append_assistant_message(pane, "post-roll", source="claude",
                                         turn_pos=3)["chat_id"]

    rows = {r["chat_id"]: r for r in store.list_chats(limit=20)}
    assert rows[old]["rolled_to"] == new and rows[old]["rolled_from"] == ""
    assert rows[new]["rolled_from"] == old and rows[new]["rolled_to"] == ""
    assert store.read_chat(new)["rolled_from"] == old
    assert store.read_chat(old)["rolled_to"] == new


# ============================================================================
# B. REGISTRY MAPPING — pane/session -> chat survives the roll
# ============================================================================

def test_REGISTRY_the_entry_is_REPOINTED_not_duplicated(chatdir, monkeypatch):
    """REVERT-PROBE TARGET: ``_roll_chat`` step 4.

    Drop the re-point and the pane keeps resolving to the closed segment: every following append
    hits the cap, rolls AGAIN, and the conversation forks into a new empty segment per sweep tick.
    The entry must MOVE — one identity, one entry, now naming the active segment."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(5)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    new = store.append_assistant_message(pane, "post-roll", source="claude",
                                         turn_pos=3)["chat_id"]

    reg = store._load_pane_registry()
    entries = [e for e in reg["panes"].values() if e.get("pane_id") == "roll5"]
    assert len(entries) == 1, f"one identity, one entry — got {entries}"
    assert entries[0]["chat_id"] == new
    assert entries[0]["identity"] == store._identity_key(pane), "keyed by the SAME identity"
    # and the roll is a one-off: the next appends stay in the new segment
    for i in range(4):
        assert store.append_assistant_message(pane, f"reply {i}", source="claude",
                                              turn_pos=4 + i)["chat_id"] == new
    assert len({p.name for p in chatdir.glob("*.md")}) == 2, "two segments, not six"


def test_REGISTRY_a_LOST_entry_recovers_the_ACTIVE_segment_not_the_oldest(chatdir, monkeypatch):
    """Design R7, and the most subtle thing on this card.

    ``ids.find_by_identity`` answers EARLIEST-first, deliberately: it exists so a pane whose
    registry entry was lost to a write race re-finds the chat carrying its accumulated history
    instead of splitting it. Once a conversation is a CHAIN, the earliest is the OLDEST segment —
    closed and at the cap. Recovering that one would append, hit the cap, roll again, and fork a
    second chain off the middle of the first.

    REVERT-PROBE TARGET: the ``_chain_head`` call in ``chat_for_pane``'s recovery branch."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(6)
    first = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    # DISTINCT CLOCKS PER SEGMENT, and this is not cosmetic. `find_by_identity` sorts on
    # reserved_at and breaks ties on the id — three segments minted inside one second would order
    # by random hex, so a test that asserted "the newest wins" would pass or fail on entropy. The
    # ids embed their mint time, so an explicit clock makes both the order and this test exact.
    t1 = timekeeper.now_local() + timedelta(minutes=1)
    t2 = timekeeper.now_local() + timedelta(minutes=2)
    _at_the_cap(first, monkeypatch)
    second = store.append_assistant_message(pane, "post-roll", source="claude",
                                            turn_pos=3, now=t1)["chat_id"]
    _at_the_cap(second, monkeypatch)
    third = store.append_assistant_message(pane, "post-roll two", source="claude",
                                           turn_pos=4, now=t2)["chat_id"]
    assert len({first, second, third}) == 3
    assert first < second < third, "the chain is in mint order — the tie-break cannot decide it"
    assert store.ids.find_by_identity(store._identity_key(pane))[0] == first, (
        "and the recovery path really does start from the OLDEST segment, which is the whole "
        "hazard: without the forward walk it would resume a closed file")

    # the write race: the pane_registry entry disappears, the id registry does not
    store._atomic_write_json(store._pane_registry_path(), {"panes": {}})
    store._DEDUP_CACHE.clear()

    got = store.chat_for_pane(pane)
    assert got["chat_id"] == third, (
        "recovery must walk rolled_to to the OPEN segment; landing on the earliest resumes a "
        "closed one and forks the chain")
    assert got["created"] is False, "and it is a recovery, not a fresh mint"


def test_REGISTRY_a_DANGLING_forward_link_stops_the_walk(chatdir, monkeypatch):
    """Design R9 + the crash window. A roll that died between "write rolled_to" and "write the new
    segment" leaves the old file naming a successor that is not on disk. The head is then still
    the last segment that EXISTS — following a link to nothing would resolve the pane to a chat
    with no file and re-create it empty, orphaning the history."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(7)
    chat = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    ghost = "chat_20260812_010203_deadbeef"
    path = store._find_chat_file(chat)
    path.write_text(store._rewrite_frontmatter(path.read_text(encoding="utf-8"),
                                               {"rolled_to": ghost}), encoding="utf-8")
    assert store._chain_head(chat) == chat
    store._atomic_write_json(store._pane_registry_path(), {"panes": {}})
    store._DEDUP_CACHE.clear()
    assert store.chat_for_pane(pane)["chat_id"] == chat


def test_REGISTRY_an_interrupted_roll_is_ADOPTED_not_duplicated(chatdir, monkeypatch):
    """Design 3.2's idempotency requirement, exercised at the real crash window.

    The backlink is written FIRST precisely so this is cheap: the old segment names its successor,
    so the retry adopts that id instead of minting a second one. Two segments minted for one roll
    would leave a reserved id with a file nothing points at — a fragment of transcript orphaned on
    disk, which is the split this card exists to prevent."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(8)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)

    # crash the roll AFTER the backlink + the new file, BEFORE the registry re-point
    real_save = store._save_pane_registry
    monkeypatch.setattr(store, "_save_pane_registry",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("crash")))
    assert store.append_assistant_message(pane, "the interrupted reply", source="claude",
                                          turn_pos=3)["skipped"] == "size_cap"
    named = store._frontmatter_head(old)["rolled_to"]
    assert store._find_chat_file(named) is not None, "the half-rolled segment is on disk"
    minted_before = len(store.list_chats(limit=20))

    monkeypatch.setattr(store, "_save_pane_registry", real_save)
    out = store.append_assistant_message(pane, "the interrupted reply", source="claude",
                                         turn_pos=3)
    assert out["appended"] is True and out["chat_id"] == named, "ADOPTED, not re-minted"
    assert len(store.list_chats(limit=20)) == minted_before, "no second segment"
    assert _texts(named) == [("assistant", "the interrupted reply")]


# ============================================================================
# C. DEDUP RESEED — the boundary neither re-emits nor drops turns
# ============================================================================

def test_DEDUP_the_boundary_does_not_RE_EMIT_what_the_old_segment_holds(chatdir, monkeypatch):
    """REVERT-PROBE TARGET: the carry in ``_chain_turns`` / ``_seed_assistant``.

    This is the failure the roll would otherwise CREATE. The sweep re-offers the pane tail every
    tick; a fresh segment seeded from its own (empty) file cannot see that those turns are already
    durable, so the whole visible tail is re-appended into the new file — one conversation, its
    last screenful stored twice, which is exactly the post-restart duplication class the lazy
    reseed was built to kill."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(9)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    new = store.append_assistant_message(pane, "the reply that did not fit",
                                         source="claude", turn_pos=3)["chat_id"]

    # the sweep comes round again with the SAME screen: both old replies plus the new one
    for again in ("first reply", "second reply", "the reply that did not fit"):
        out = store.append_assistant_message(pane, again, source="claude", turn_pos=3)
        assert out["appended"] is False, f"{again!r} is already durable — it must not re-append"
        assert out["skipped"] in ("duplicate", "fragment", "stale-representation")
    assert _texts(new) == [("assistant", "the reply that did not fit")], (
        "the new segment holds exactly the one turn that belongs to it")


def test_DEDUP_the_USER_trail_carries_so_the_ordinal_anchor_survives(chatdir, monkeypatch):
    """The user half of the same failure, and it needs its own assertion because it fails through
    a different mechanism: the ordinal rule anchors the visible user sequence against ``V``, and a
    fresh segment's ``V`` is empty, so every user turn on screen reads as a position the chat does
    not hold yet and gets written again."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(10)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    new = store.append_assistant_message(pane, "post-roll", source="claude",
                                         turn_pos=3)["chat_id"]

    assert store._seed_users(new) == ["first question", "second question"], (
        "the new segment's V is seeded across the boundary")
    screen = ["❯ user", "first question", "", "● assistant", "first reply", "",
              "❯ user", "second question", "", "● assistant", "second reply", ""]
    for _ in range(3):                       # three sweeps of the unchanged screen
        store.sync_messages(pane, screen, source="claude")
    assert [t for t in _texts(new) if t[0] == "user"] == [], (
        "not one of the on-screen user turns was re-written into the new segment")


def test_DEDUP_a_LEDGER_REPLAY_across_the_boundary_is_a_skip_not_a_turn(chatdir, monkeypatch):
    """Design 3.5.3. The consumer replays from its last durable cursor after a restart, and every
    replayed event is one ptyd already numbered. No text comparison can tell that replay from the
    same sentence genuinely sent twice — the sequence number can, and the new segment has to
    inherit the numbers the old one holds or the replay lands as a fresh turn."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(11)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    new = store.append_user_message(pane, "the turn after the roll", source=ingress.SENDBOX,
                                    input_seq=3, session_started_at=1700000000.0)["chat_id"]
    assert new != old

    out = store.append_user_message(pane, "first question", source=ingress.SENDBOX, input_seq=1,
                                    session_started_at=1700000000.0)
    assert out.get("skipped") == "replayed_seq", (
        "seq 1 is durable in the CLOSED segment — replaying it must not write a second copy")
    assert [t for t in _texts(new) if t[0] == "user"] == [("user", "the turn after the roll")]


def test_DEDUP_the_COLD_seed_answers_exactly_what_the_warm_one_does(chatdir, monkeypatch):
    """Design 3.5.4 — the restart leg, and the reason the roll does NOT prime the new bucket by
    copying the old chat's in-memory one.

    That copy would be a superset (the whole segment, versus one ring's worth from disk), so the
    two paths would answer differently for an old turn and a restart would change the store's
    behaviour. Seeding both from disk makes them identical by construction; this is the assertion
    that keeps it that way."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(12)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    # turn_pos 2 is what the sweep computes here: two user turns precede this reply, and they are
    # in the CLOSED segment — which is the whole reason the anchor has to be chain-relative.
    new = store.append_assistant_message(pane, "post-roll", source="claude",
                                         turn_pos=2)["chat_id"]

    warm_a = store.dedup_bucket(new, "assistant", lambda: store._seed_assistant(new))
    warm_u = list(store.dedup_bucket(new, "user", lambda: store._seed_users(new)))
    warm_k = set(store.dedup_bucket(new, "ledger_keys", lambda: store._seed_ledger_keys(new)))
    warm = ({**warm_a, "hashes": set(warm_a["hashes"]), "recent": list(warm_a["recent"])},
            warm_u, warm_k)

    store._DEDUP_CACHE.clear()               # the observatory restarts; nothing in RAM
    cold = (store._seed_assistant(new), store._seed_users(new), store._seed_ledger_keys(new))
    assert cold == warm, "a restart must not change what the store believes it already holds"
    assert cold[0]["last_pos"] == 2, (
        "the anchor is CHAIN-relative, because the position the sweep hands down is: it counts "
        "the two user turns that live in the closed segment. Rebuild it segment-relative and the "
        "restart hands a position-anchoring store module a number the sweep never uses, so every "
        "replace-on-grow at the boundary becomes an append")


def test_DEDUP_the_carry_is_BOUNDED_by_the_window_not_by_the_chain(chatdir, monkeypatch):
    """Design A2. The alternative (seed the whole previous segment) grows with the CHAIN, not per
    roll: after four rolls a cold restart would read 32 MiB to seed one chat. The window is what
    keeps the walk flat no matter how many segments a conversation accumulates.

    Built with a 4 KiB window and segments larger than it, so the cut is real and not an artefact
    of everything happening to fit."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    monkeypatch.setattr(store, "_ROLL_CARRY_BYTES", 4096)
    filler = "f" * 6000
    pane = _pane(13)
    first = store.chat_for_pane(pane)["chat_id"]
    store.append_assistant_message(pane, "the oldest reply of all", source="claude", turn_pos=1)
    store.append_assistant_message(pane, filler, source="claude", turn_pos=1)
    _at_the_cap(first, monkeypatch)
    second = store.append_assistant_message(pane, "the middle reply", source="claude",
                                            turn_pos=2)["chat_id"]
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    store.append_assistant_message(pane, filler + "2", source="claude", turn_pos=2)
    store.append_assistant_message(pane, "the last thing said before the second roll",
                                   source="claude", turn_pos=2)
    _at_the_cap(second, monkeypatch)
    third = store.append_assistant_message(pane, "the newest reply", source="claude",
                                           turn_pos=3)["chat_id"]
    assert len({first, second, third}) == 3

    carried, own = store._chain_turns(third)
    texts = [t["text"] for t in carried]
    assert [t["text"] for t in own] == ["the newest reply"]
    assert "the last thing said before the second roll" in texts, (
        "the TAIL of the immediately previous segment is inside the window and is carried")
    assert "the middle reply" not in texts, (
        "its head is not: a 4 KiB window over a >6 KiB segment cuts, and the cut is what bounds "
        "the walk")
    assert "the oldest reply of all" not in texts, (
        "and the segment beyond the window is never even opened — the pane cannot re-offer it, "
        "so carrying it would only re-grow the unbounded per-chat set the file cap exists to "
        "bound")
    # the cut lands on a TURN boundary: a truncated first section is dropped, never mis-split
    # into a shorter turn that would then read as a distinct one.
    assert all(t["text"] in ("the last thing said before the second roll", filler + "2")
               for t in carried), texts


def test_DEDUP_a_DELETED_ancestor_degrades_instead_of_raising(chatdir, monkeypatch):
    """Design R9. ``delete_chat`` is an operator surface and this increment does not change it, so
    a chain with a hole is reachable. Every walk must stop at the hole and use what it has —
    which is the pre-rollover behaviour, i.e. a duplicate at worst and never a deletion."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(14)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    new = store.append_assistant_message(pane, "post-roll", source="claude",
                                         turn_pos=3)["chat_id"]
    store._find_chat_file(old).unlink()
    store._DEDUP_CACHE.clear()

    assert store._chain_turns(new) == ([], store.read_chat(new)["turns_detail"])
    assert store._seed_users(new) == []
    assert store._seed_ledger_keys(new) == set()
    assert store.append_assistant_message(pane, "still working", source="claude",
                                          turn_pos=4)["appended"] is True


# ============================================================================
# D. TURN ORDERING — including pos_base
# ============================================================================

def test_ORDER_the_chain_read_in_sequence_is_the_conversation_in_order(chatdir, monkeypatch):
    """Nothing reordered and nothing lost: the segments concatenated ARE the transcript, and each
    turn appears exactly once across the chain."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(15)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    store.append_user_message(pane, "third question", source=ingress.SENDBOX, input_seq=3,
                              session_started_at=1700000000.0)
    new = store.lookup_chat_id(pane)
    store.append_assistant_message(pane, "third reply", source="claude", turn_pos=3)

    chain = _texts(old) + _texts(new)
    assert chain == [("user", "first question"), ("assistant", "first reply"),
                     ("user", "second question"), ("assistant", "second reply"),
                     ("user", "third question"), ("assistant", "third reply")]
    assert len(chain) == len(set(chain)), "and nothing appears twice"


def test_ORDER_pos_base_keeps_the_reply_on_its_own_prompt_across_the_boundary(chatdir,
                                                                              monkeypatch):
    """The ``pos_base`` alignment named on the card, exercised where the roll makes it hardest.

    ``pos_base`` derives the assistant position from the best contiguous alignment of the VISIBLE
    user sequence against the STORED one. After a roll the stored sequence for the new segment
    comes from the CARRY, so a carry that dropped or reordered turns would shift every position by
    the size of its error — and a shifted position is what once made a streaming reply append a
    growth partial beside itself, twice per replay.

    Asserted at the layer where the semantics live: the position the walk actually hands to the
    store module, captured from the real ``sync_messages`` call rather than inferred from the
    file it happened to produce."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(16)
    old = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(old, monkeypatch)
    new = store.append_assistant_message(pane, "the reply that did not fit",
                                         source="claude", turn_pos=3)["chat_id"]

    seen = []
    real = store.append_assistant_message
    def _spy(pane_, text, **kw):
        seen.append((text, kw.get("turn_pos")))
        return real(pane_, text, **kw)
    monkeypatch.setattr(store, "append_assistant_message", _spy)
    # the screen still shows the WHOLE conversation, including the two turns that scrolled into
    # the closed segment — the window the roll does not change
    store.sync_messages(pane, ["❯ user", "first question", "", "● assistant", "first reply", "",
                               "❯ user", "second question", "", "● assistant", "second reply", "",
                               "● assistant", "the reply that did not fit", ""],
                        source="claude")
    assert [p for _t, p in seen] == [1, 2, 2], (
        f"positions {seen} — a carry that lost or reordered a user turn shifts every one of "
        "these, and a shifted position is a lost or duplicated reply")
    assert _texts(new) == [("assistant", "the reply that did not fit")], "and nothing new landed"


# ============================================================================
# R4 / R5 — the roll's floor: when it cannot help, or fails
# ============================================================================

def test_a_roll_that_CANNOT_HELP_is_not_attempted_and_the_refusal_stands(chatdir, monkeypatch):
    """Design R4, and it is load-bearing twice over.

    Correctness: below a cap smaller than a fresh segment's own frontmatter, rolling produces
    another unusable file and the next append rolls again — an unbounded chain of empty segments,
    one per sweep tick.

    And COMPATIBILITY: ``skipped: size_cap`` is the ledger consumer's only trigger for the durable
    overflow queue (``ledger_consumer.py`` drains on it), and its whole F1 test family drives that
    path with ``_APPEND_SIZE_CAP = 1``. A rollover that made the refusal unreachable would have
    retired the user side's crash-safe holder as a silent side effect."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 1)
    pane = _pane(17)
    chat = store.chat_for_pane(pane)["chat_id"]
    before = sorted(p.name for p in chatdir.glob("*.md"))
    for _ in range(5):
        out = store.append_user_message(pane, "no room anywhere", source=ingress.SENDBOX)
        assert out["skipped"] == "size_cap"
        assert out["chat_id"] == chat
    assert sorted(p.name for p in chatdir.glob("*.md")) == before, (
        "not one empty segment was minted — this is the non-looping proof")
    assert store._frontmatter_head(chat).get("rolled_to") in (None, "")


def test_a_roll_that_FAILS_falls_back_to_the_refusal_and_never_half_rolls(chatdir, monkeypatch):
    """Design R5. Minting, the header rewrite and the registry save can all fail on a full disk.
    The turn must land on today's refusal — durable via the consumer's queue on the user path,
    re-offered on the assistant path — and the chat must not be left half-rolled."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", _ROOMY)
    pane = _pane(18)
    chat = store.chat_for_pane(pane)["chat_id"]
    _seed_a_conversation(pane)
    _at_the_cap(chat, monkeypatch)
    monkeypatch.setattr(store.ids, "new_chat_id",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("no space left")))

    out = store.append_user_message(pane, "the turn that cannot land", source=ingress.SENDBOX)
    assert out["ok"] is True and out["skipped"] == "size_cap"
    assert out["chat_id"] == chat, "still the same chat — nothing moved"
    assert store._frontmatter_head(chat).get("rolled_to") in (None, ""), "and no dangling link"
    assert store.lookup_chat_id(pane) == chat
    assert store._DEDUP_CACHE[chat]["roll_failures"] == 1

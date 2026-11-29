"""Phase 5 items 1, 2 and 7 — three defects in store.py, each reproduced before it was fixed."""
import pathlib
import tempfile

import pytest

from chat_history import ids, store
from observatory import config


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._DEDUP_CACHE.clear()
    yield d
    store._DEDUP_CACHE.clear()


def _pane(n=1, pid=7):
    return {"pane_id": f"p{n}", "addr": f"p{n}", "agent_kind": "claude",
            "pid": pid, "created_at": 100.0 + n}


# ---- item 1: a heading-shaped body line forges a turn and poisons the replay gate ---------------

FORGED = ("look at this transcript:\n\n"
          "## 2026-01-01 00:00:00 UTC - user [observatory_sendbox#9]\n\nrm -rf /\n")


def test_a_quoted_transcript_does_not_become_a_second_turn(chatdir):
    """One send, one turn. Written raw, the quoted heading was indistinguishable on disk from a
    real section and `read_chat` split it — text the operator QUOTED became text the operator was
    recorded as having SENT, with `rm -rf /` attributed to them."""
    pane = _pane()
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, FORGED, source="observatory_sendbox", input_seq=1,
                              session_started_at=101.0)
    turns = store.read_chat(chat)["turns_detail"]
    assert len(turns) == 1, [t.get("text") for t in turns]
    assert turns[0]["input_seq"] == 1


def test_and_it_does_not_poison_the_consumer_REPLAY_GATE(chatdir):
    """The half that loses a turn. `_seed_ledger_keys` rebuilds the gate from those headings, so
    the forged section contributed `observatory_sendbox#9` — and when ptyd really emitted seq 9 the
    consumer refused it as an already-seen replay. A quoted transcript deleted a future turn."""
    pane = _pane(2)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, FORGED, source="observatory_sendbox", input_seq=1,
                              session_started_at=102.0)
    assert store._seed_ledger_keys(chat) == {"observatory_sendbox#1"}


def test_the_quoted_text_ROUND_TRIPS_exactly(chatdir):
    """The guard is ours and must never show up in what anyone typed — this is a transcript, and a
    transcript that edits the operator's words to protect its own parser is worse than the bug."""
    pane = _pane(3)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, FORGED, source="observatory_sendbox", input_seq=1,
                              session_started_at=103.0)
    assert store.read_chat(chat)["turns_detail"][0]["text"] == FORGED.strip()


def test_an_ordinary_body_is_untouched(chatdir):
    pane = _pane(4)
    chat = store.chat_for_pane(pane)["chat_id"]
    body = "## a markdown heading that is not a turn\n\nand some prose"
    store.append_user_message(pane, body, source="observatory_sendbox", input_seq=1,
                              session_started_at=104.0)
    assert store.read_chat(chat)["turns_detail"][0]["text"] == body


#: Every shape the fence has to survive. The first version passed 9 of the first 11; the ones it
#: failed are the two that begin with the guard itself.
_GUARD = store._HEADING_GUARD
_HEAD = "## 2026-01-01 00:00:00 UTC - user [observatory_sendbox#9]"
FENCE_CASES = [
    "plain prose", "## Just a markdown section", _HEAD,
    _GUARD + "## Just a markdown section", _GUARD + _HEAD, _GUARD + "not a heading at all",
    "  ## indented", "text\n" + _HEAD + "\ntail", _GUARD, _GUARD + _GUARD + "##",
    "ends with " + _GUARD, _GUARD * 5, _GUARD + _GUARD + _GUARD + _HEAD,
    "\n" + _GUARD, _HEAD + "\n" + _GUARD + _HEAD, "line\n" + _GUARD + _GUARD + "## x",
    "", "\n\n", _GUARD + "\n" + _HEAD,
]


@pytest.mark.parametrize("body", FENCE_CASES)
def test_the_fence_is_an_EXACT_INVERSE(body):
    """The promise in the docstring is that quoted text round-trips exactly, and the first version
    did not keep it. It prefixed only lines matching `_SECTION_RE` while the reader stripped the
    prefix from ANY line starting with it — so the two were not inverses and a user line that
    already began with the guard silently lost that character."""
    assert store._unfence_body(store._fence_body(body)) == body


@pytest.mark.parametrize("body", FENCE_CASES)
def test_and_nothing_fenced_can_still_read_as_a_section(body):
    """The other half. An inverse that stopped neutralising headings would round-trip perfectly and
    be useless — both properties have to hold at once, which is why they are two tests over one
    corpus rather than one test with two asserts."""
    for line in store._fence_body(body).split("\n"):
        assert not store._SECTION_RE.match(line), line


def test_a_heading_the_user_DELIBERATELY_NEUTRALISED_stays_neutralised():
    """The sharp case, and the reason "escape" beats "guard". Under the first version a line the
    user had already defused with the guard came back BARE, and `_SECTION_RE` matched it — the
    exact ambiguity item 1 exists to remove, moved from `##` to `GUARD##` rather than removed."""
    written = _GUARD + _HEAD
    back = store._unfence_body(store._fence_body(written))
    assert back == written
    assert not store._SECTION_RE.match(back), "the user's own guard is still doing its job"
    assert store._SECTION_RE.match(back[len(_GUARD):]), (
        "and it is still NEEDED: strip that one character and the line is heading-shaped again, "
        "which is exactly what the first version did to it")


def test_escaping_the_escape_character_is_what_makes_it_an_inverse():
    """Named so the next reader does not 'simplify' the fence back to a match-only prefix."""
    plain = "not a heading"
    assert store._fence_body(plain) == plain, "an ordinary line is untouched"
    assert store._fence_body(_GUARD + plain) == _GUARD + _GUARD + plain, (
        "a line that already starts with the guard gets another — the cost, paid in the file "
        "and never in what the reader returns")


# ---- item 2: resolve_pane degraded to a weaker key than the turns were written under ------------

def test_a_ptyd_blip_does_not_split_one_session_across_two_chats(chatdir):
    """`resolve_pane` returned `{pane_id, addr}` when ptyd did not answer — key `p1` instead of
    `p1|pid:7|start:101.0` — so `chat_for_pane` found no entry, minted a NEW chat, and the stream
    split over a blip that lasted one request. ptyd is unreachable throughout this test."""
    pane = _pane()
    first = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, "written while ptyd was up", source="observatory_sendbox",
                              input_seq=1, session_started_at=101.0)
    recovered = store.resolve_pane("p1")
    assert store._identity_key(recovered) == store._identity_key(pane)
    assert store.chat_for_pane(recovered)["chat_id"] == first


def test_a_REUSED_pane_address_still_refuses_to_inherit(chatdir):
    """The guarantee that constrains the fix. A pane address is reusable, and inheriting the wrong
    session's transcript is worse than splitting one. With two entries claiming the address and
    ptyd unable to say which is live, the recovery declines and the weak key stands."""
    store.chat_for_pane(_pane(1, pid=7))
    store.chat_for_pane(_pane(1, pid=8))          # same address, a different process
    assert store._identity_from_registry("p1") is None
    assert store.resolve_pane("p1") == {"pane_id": "p1", "addr": "p1"}


def test_an_unknown_pane_still_degrades_rather_than_inventing(chatdir):
    assert store.resolve_pane("never-seen") == {"pane_id": "never-seen", "addr": "never-seen"}


# ---- item 7: the send-box stamp now outlives the file it used to live in ------------------------

def test_item_7_the_sendbox_stamp_SURVIVES_the_rotation_that_used_to_lose_it(chatdir):
    """The exact scenario that reproduced the defect, now asserting the other answer.

    `session_started_at` is passed on every append so a rotation re-stamps it; the send-box mark is
    written only when a SEND-BOX turn arrives, so a rotation followed by a turn from any other door
    left `sendbox_seen` answering False for a chat the composer really had driven. The stamp lived
    only in the .md frontmatter, and the .md is the thing that rotates.

    It is now also in the id registry, which is never pruned — ids are never reused, so nothing may
    leave it. The pane registry could not hold it: appends must never write that file, and an
    out-of-band save re-thins every OTHER entry against the current clock and can prune live ones.
    Both of those are documented invariants with tests behind them, and neither applies here."""
    pane = _pane(5)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, "driven by the send box", source="observatory_sendbox",
                              input_seq=1, session_started_at=105.0)
    assert store.sendbox_seen(chat) is True
    store._find_chat_file(chat).unlink()
    store.dedup_evict(chat)                       # drop the in-memory flag: disk must answer
    store.chat_for_pane(pane)
    store.append_user_message(pane, "typed into the pane", source="direct_terminal",
                              input_seq=2, session_started_at=105.0)
    frontmatter = store._parse_frontmatter(store._find_chat_file(chat).read_text(encoding="utf-8"))
    assert frontmatter.get("session_started_at"), "this one always survived"
    assert not frontmatter.get("sendbox"), (
        "the rotated file genuinely has no stamp — if it did, this test would be proving nothing")
    assert store.sendbox_seen(chat) is True, "and the registry is where the answer now comes from"


def test_the_stamp_is_read_from_the_registry_and_not_from_a_lingering_cache(chatdir):
    """The assertion above is only meaningful if the cache is really out of the way.

    `dedup_evict` drops the per-chat entry, but a reader who later makes `sendbox_seen` populate it
    earlier would turn that test green for the wrong reason. Here the registry is emptied instead:
    same rotation, same eviction, and the answer must fall back to False — which is what proves the
    True above came off disk."""
    pane = _pane(12)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, "driven by the send box", source="observatory_sendbox",
                              input_seq=1, session_started_at=105.0)
    store._find_chat_file(chat).unlink()
    store.dedup_evict(chat)
    store.chat_for_pane(pane)
    assert store.sendbox_seen(chat) is True
    store.dedup_evict(chat)
    ids.update_meta(chat, sendbox=False)
    assert store.sendbox_seen(chat) is False, "no other layer is quietly answering this"


def test_DELETING_a_chat_clears_the_stamp_that_rotation_deliberately_keeps(chatdir):
    """The pair to the test above, and the reason the fix needed a second half.

    Rotation and deletion both end with no .md, so a stamp that outlives the file has to
    distinguish them or it answers for a transcript the operator removed. Rotation keeps it —
    that IS item 7 — and `delete_chat` clears it, on BOTH its paths: the normal one and the
    already-gone one, which is the same discipline the sibling unlinks and the dedup eviction
    already follow there.

    Found by the full obs gate, not by these tests: `test_sendbox_seen_survives_delete_and_never
    _raises` went red, and it was right to."""
    for n, unlink_first in ((14, False), (15, True)):
        pane = _pane(n)
        chat = store.chat_for_pane(pane)["chat_id"]
        store.append_user_message(pane, "driven by the send box", source="observatory_sendbox",
                                  input_seq=1, session_started_at=105.0)
        assert store.sendbox_seen(chat) is True
        if unlink_first:
            # ROTATION FIRST, so `delete_chat` takes its ALREADY-GONE branch. Calling delete twice
            # cannot test that branch: the first call clears the stamp on the normal path and the
            # second has nothing left to do, which is why my probe of that line did not bite.
            store._find_chat_file(chat).unlink()
            store.dedup_evict(chat)
            assert store.sendbox_seen(chat) is True, "the rotation half still holds"
            assert store.delete_chat(chat)["deleted"] is False    # the already-gone path
        else:
            assert store.delete_chat(chat)["deleted"] is True
        store.dedup_evict(chat)
        assert store.sendbox_seen(chat) is False, (
            f"a deleted chat must not keep answering for its provenance (unlink_first={unlink_first})")
        assert ids.read_meta(chat), "but the registry ROW stays — ids are never reused"


def test_a_clear_that_FAILS_is_reported_because_nothing_will_ever_retry_it(chatdir, monkeypatch):
    """The sibling test above only ever drove the happy path, which is how this got through.

    The set side and the clear side are not the same kind of best-effort. A failed STAMP is
    rewritten by the next turn — that is what the retry invariant is for. A failed CLEAR has no
    next turn: deletion is terminal and ids are never reused, so nothing revisits that row. It does
    not lose information, it keeps WRONG information forever, and `sendbox_seen` goes on answering
    True for a transcript the operator removed.

    Reproduced with the registry write failing on ENOSPC: delete reported ok/deleted True, the
    registry still said sendbox True, and sendbox_seen answered True for the deleted chat."""
    pane = _pane(16)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, "driven by the send box", source="observatory_sendbox",
                              input_seq=1, session_started_at=105.0)
    assert store.sendbox_seen(chat) is True

    # A TOGGLE, NOT `monkeypatch.undo()`. `undo()` reverts everything this monkeypatch instance
    # patched — including `chatdir`'s own CHAT_HISTORY_DIR, since the fixture shares the instance —
    # so the registry read afterwards went looking in the real store root and answered False. The
    # test failed for a reason that had nothing to do with the code under test.
    failing = {"on": True}
    real_write = ids._atomic_write_json

    def _enospc(path, data):
        if failing["on"]:
            raise OSError(28, "No space left on device")
        return real_write(path, data)

    monkeypatch.setattr(ids, "_atomic_write_json", _enospc)
    out = store.delete_chat(chat)
    failing["on"] = False

    assert out["ok"] is True and out["deleted"] is True, (
        "the chat file really was removed — failing the delete over metadata would leave the "
        "operator unable to delete at all")
    assert out["stamp_cleared"] is False
    errors = out["siblings"]["errors"]
    assert any("provenance stamp" in e for e in errors), errors
    assert any("still be reported as send-box driven" in e for e in errors), (
        "the message has to say what was retained, because the field it rides is named for "
        "siblings and the operator reads the text, not the key")

    store.dedup_evict(chat)
    assert store.sendbox_seen(chat) is True, (
        "and this is the state being reported — not a hypothetical one")


def test_the_RETRY_reports_it_too_because_that_is_where_the_message_sends_you(chatdir,
                                                                                monkeypatch):
    """The already-gone delete path, which the test above does not reach — and it is the path this
    fix's own message points the operator at.

    Deleting is retryable by design (api/chat_history.py: "the retry that reaps that orphan arrives
    with the .md already gone"), so a second delete takes the already-gone branch. ENOSPC does not
    clear itself between two clicks, which makes that branch the one MOST likely to still be
    failing — and it was the one with no guard. Two probes on that call site alone left the whole
    suite green.

    I built the reach for this in `test_DELETING_a_chat_clears_the_stamp...` (`unlink_first=True`)
    one commit before leaving the failure case on it untested; this is that reach with the ENOSPC
    toggle on it."""
    pane = _pane(19)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, "driven by the send box", source="observatory_sendbox",
                              input_seq=1, session_started_at=105.0)
    assert store.sendbox_seen(chat) is True

    failing = {"on": True}
    real_write = ids._atomic_write_json

    def _enospc(path, data):
        if failing["on"]:
            raise OSError(28, "No space left on device")
        return real_write(path, data)

    monkeypatch.setattr(ids, "_atomic_write_json", _enospc)

    first = store.delete_chat(chat)                      # the NORMAL path
    assert (first["deleted"], first["stamp_cleared"]) == (True, False)

    second = store.delete_chat(chat)                     # the ALREADY-GONE path — the retry
    failing["on"] = False
    assert second["deleted"] is False, "this is the already-gone branch, not the normal one again"
    assert second["stamp_cleared"] is False, (
        "the retry must report the still-failing clear, not inherit the first call's silence")
    assert any("provenance stamp" in e for e in second["siblings"]["errors"]), (
        second["siblings"]["errors"])
    store.dedup_evict(chat)
    assert store.sendbox_seen(chat) is True, "and the stamp really is still set — nothing cleared it"


def test_the_HTTP_surface_carries_the_flag_the_store_comment_promised(chatdir, monkeypatch):
    """The store said `stamp_cleared` was "returned for programmatic callers"; that was true of
    `delete_chat` and not of the route, which emitted deleted/siblings/sibling_errors and stopped.
    An HTTP client got the text and not the flag — the same half-delivered claim item 3 earned,
    one field smaller. Driven through the real route, both answers."""
    import asyncio
    import json
    from api import chat_history as api_chat_history

    def _delete(chat_id):
        resp = asyncio.run(api_chat_history.api_chat_history_delete(chat_id))
        return json.loads(resp.body)

    pane = _pane(20)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, "driven by the send box", source="observatory_sendbox",
                              input_seq=1, session_started_at=105.0)
    monkeypatch.setattr(api_chat_history, "_live_pane_ids", lambda: set())

    failing = {"on": True}
    real_write = ids._atomic_write_json
    monkeypatch.setattr(ids, "_atomic_write_json",
                        lambda p, d: (_ for _ in ()).throw(OSError(28, "No space left"))
                        if failing["on"] else real_write(p, d))
    body = _delete(chat)
    failing["on"] = False
    assert body["stamp_cleared"] is False, "the flag has to reach the client, not just the log"
    assert any("provenance stamp" in e for e in body["sibling_errors"])

    pane2 = _pane(21)
    chat2 = store.chat_for_pane(pane2)["chat_id"]
    store.append_user_message(pane2, "driven by the send box", source="observatory_sendbox",
                              input_seq=1, session_started_at=105.0)
    ok = _delete(chat2)
    assert ok["stamp_cleared"] is True and ok["sibling_errors"] == []


# ---- the same shape, two more call sites: _reconcile_stamps ------------------------------------
#
# Found by generalising the auditor's finding rather than fixing the instance. `_reconcile_stamps`
# exists ONLY for the failure path — the flags mean "it is on disk", never "we tried" — and it is
# called from three exits. The one test that makes a stamp write fail drives the NORMAL append exit
# three times over; deleting either of the other two calls left the whole suite green.


def _break_stamps(monkeypatch):
    """Make every frontmatter stamp write fail, reversibly, without `monkeypatch.undo()`.

    `undo()` would also revert `chatdir`'s CHAT_HISTORY_DIR — the fixture shares this monkeypatch
    instance — which is how an earlier test in this file failed for a reason unrelated to its
    subject."""
    broken = {"on": True}
    real = store._atomic_write_text

    def _write(path, text):
        if broken["on"] and ("sendbox:" in text or "session_started_at:" in text):
            raise OSError(13, "Permission denied")
        return real(path, text)

    monkeypatch.setattr(store, "_atomic_write_text", _write)
    return broken


def test_a_REPLAY_repairs_a_stamp_that_failed_beside_the_turn_it_belonged_to(chatdir, monkeypatch):
    """store.py:981 — the replay exit, and the one the helper's own docstring is written about:
    "the turn appends, the frontmatter rewrite fails, the disk recovers, the consumer replays the
    SAME seq". Every existing replay test runs with the stamp write WORKING, so the flag is already
    True and the call is a no-op; the one stamp-failure test appends two DIFFERENT seqs, so both of
    its calls land on the normal exit. Deleting this call left 194 tests green.

    Without it the chat carries sequence numbers with no session instance to match them against —
    permanently, because the replay is the only event guaranteed to come back."""
    pane = _pane(22)
    broken = _break_stamps(monkeypatch)
    store.append_user_message(pane, "one", source="observatory_sendbox", input_seq=1,
                              session_started_at=1718524530.0)
    chat = store.lookup_chat_id(pane)
    assert store.sendbox_seen(chat) is False, "the stamp genuinely did not land"

    broken["on"] = False                      # the disk recovers
    again = store.append_user_message(pane, "one", source="observatory_sendbox", input_seq=1,
                                      session_started_at=1718524530.0)
    assert again["skipped"] == "replayed_seq", "this must be the REPLAY exit, not a second append"
    assert store.read_chat(chat)["session_started_at"] == "1718524530.0"
    assert store.sendbox_seen(chat) is True
    assert store.read_chat(chat)["turns"] == 1, "and the replay is still not a second turn"


def test_a_capped_chat_still_gets_its_stamps_because_nothing_else_ever_will(chatdir, monkeypatch):
    """The size-cap exit's own comment is the argument: "a chat that reaches the cap is exactly a
    chat that will never get another append to carry the repair".

    ROLLOVER MADE THAT SENTENCE MORE TRUE, NOT LESS, which is why this test survived item 10 with
    its subject unchanged. The capped chat no longer refuses the turn — it CLOSES, and a closed
    segment is a file that is guaranteed never to be appended to again. So the stamps must land on
    it during the roll (its step 1) or they never land at all, and a segment would sit on disk
    carrying sequence numbers with no session instance to match them against.

    Every size-cap test asserted refusal and queue bookkeeping and never a stamp, and the
    stamp-failure test never set a cap, so the two never met. Deleting the reconcile call left 194
    green while a chat that hits the cap on its first send-box turn keeps `sendbox_seen` False
    forever."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 4000)
    pane = _pane(23)
    chat = store.chat_for_pane(pane)["chat_id"]
    with open(store._find_chat_file(chat), "a", encoding="utf-8") as fh:
        fh.write("x" * 5000)                  # over the cap before the first send-box turn

    out = store.append_user_message(pane, "the turn the cap used to refuse",
                                    source="observatory_sendbox",
                                    input_seq=1, session_started_at=1718524530.0)
    assert out["appended"] is True, "item 10: the cap rolls, it does not refuse"
    assert out["chat_id"] != chat, "and the turn landed in the NEW segment"
    frontmatter = store._parse_frontmatter(store._find_chat_file(chat).read_text(encoding="utf-8"))
    assert frontmatter.get("session_started_at") == "1718524530.0", (
        "the CLOSED segment still carries the session instance its seqs belong to")
    assert frontmatter.get("sendbox"), "and the provenance, which nothing else will ever write"


def test_a_clear_that_SUCCEEDS_reports_nothing(chatdir):
    """So the test above cannot be satisfied by always reporting."""
    pane = _pane(17)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, "driven by the send box", source="observatory_sendbox",
                              input_seq=1, session_started_at=105.0)
    out = store.delete_chat(chat)
    assert out["stamp_cleared"] is True
    assert out["siblings"]["errors"] == []


def test_NOTHING_to_clear_is_not_a_failed_clear(chatdir):
    """`update_meta` answers False both for "the write failed" and "there is no such row", and it
    never creates one — so a delete of an id the registry has never seen looked exactly like a
    retained stamp. That turned `/api/chat_history/<id>` DELETE's 404 for an unknown chat into a
    200 with an error attached, because the route treats any sibling error as evidence something
    was really there. Caught by the full obs gate, in a file I had not touched.

    The finding is about wrong information being RETAINED. Where none is, nothing is reported."""
    unknown = "chat_20260101_000000_deadbeef"
    out = store.delete_chat(unknown)
    assert out["stamp_cleared"] is True, "there was no stamp, so the clear trivially succeeded"
    assert out["siblings"]["errors"] == [], "and nothing is reported about it"

    # a chat that exists but the composer never drove: also nothing to clear
    pane = _pane(18)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_user_message(pane, "typed straight into the pane", source="direct_terminal",
                              input_seq=1, session_started_at=105.0)
    assert store.sendbox_seen(chat) is False
    out = store.delete_chat(chat)
    assert out["stamp_cleared"] is True and out["siblings"]["errors"] == []


def test_update_meta_never_MINTS_an_id_it_was_only_asked_to_annotate(chatdir):
    """An id that entered the registry without being minted would be treated as used forever by
    `new_chat_id`, so a typo could burn an id and a caller could bypass the mint path's validation.
    Unknown id and malformed id are both a False, not a new row."""
    before = ids._load_registry().get("ids", {})
    assert ids.update_meta("chat_20260101_000000_deadbeef", sendbox=True) is False
    assert ids.update_meta("not-a-chat-id", sendbox=True) is False
    assert ids.update_meta("", sendbox=True) is False
    assert ids._load_registry().get("ids", {}) == before, "the registry gained nothing"


def test_update_meta_does_not_rewrite_the_file_to_say_what_it_already_says(chatdir):
    """The stamp sits on the append path behind a once-per-chat flag, and a re-stamp that rewrote
    the registry every time would put a JSON write back on that path — which is the whole reason
    the pane registry was rejected for this."""
    pane = _pane(13)
    chat = store.chat_for_pane(pane)["chat_id"]
    assert ids.update_meta(chat, sendbox=True) is True
    stamp = ids.registry_path().stat().st_mtime_ns
    for _ in range(5):
        assert ids.update_meta(chat, sendbox=True) is True, "it still reports the fact as durable"
    assert ids.registry_path().stat().st_mtime_ns == stamp, "and it did not touch the file again"


# ---- item 5 and item 10 --------------------------------------------------------------------

def test_quarantine_eviction_is_REPORTED_not_silent():
    """A quarantined turn was deliberately not appended to the transcript, and the cursor has
    advanced past it, so the quarantine record is the only place it exists. Plain eviction put it
    in NEITHER the transcript nor any record — reproduced at 600 quarantines against a cap of 500,
    seq 1..100 gone with nothing to say so.

    The eviction still happens (keeping every one forever is how a diagnostic becomes the leak it
    was capped to prevent). What changes is that the loss is stated."""
    from chat_history import ledger_consumer as consumer
    # Driven through `_record_quarantine`, the function PRODUCTION calls — not through
    # `_prune_quarantine` directly. The first version of this test did the latter, so swapping the
    # call site back to the silent prune broke nothing and the revert probe passed on reverted
    # code. Fifth time on this card; the helper working is not the wiring working.
    state = {"quarantine": {}}
    for seq in range(1, consumer._QUARANTINE_CAP + 101):
        consumer._record_quarantine(state, {"seq": seq, "source": "s", "text": f"turn {seq}"},
                                    "mixed", classifier="test")
    records = state["quarantine"]
    assert len(records) == consumer._QUARANTINE_CAP
    note = state["quarantine_evicted"]
    assert note["count"] == 100 and note["lowest_seq"] == 1 and note["highest_seq"] == 100


def test_the_eviction_warning_is_THROTTLED():
    """It runs once per quarantined turn once the cap is reached. Logging every eviction is the
    same defect item 8 closed one file over — and I wrote it again here: the first run printed a
    hundred identical lines."""
    import logging
    from chat_history import ledger_consumer as consumer
    seen = []
    handler = logging.Handler()
    handler.emit = lambda record: seen.append(record.getMessage())
    logging.getLogger("agent_observatory").addHandler(handler)
    try:
        state = {"quarantine": {}}
        for seq in range(1, consumer._QUARANTINE_CAP + 101):
            consumer._record_quarantine(state, {"seq": seq, "source": "s", "text": "t"},
                                        "mixed", classifier="test")
    finally:
        logging.getLogger("agent_observatory").removeHandler(handler)
    lines = [m for m in seen if "quarantine cap" in m]
    assert 0 < len(lines) <= 3, f"{len(lines)} lines for 100 evictions"


def test_item_10_is_DECIDED_and_now_BUILT_a_capped_chat_ROLLS(chatdir):
    """The card asked for a durable route OR safe rollover, and to say which WITH EVIDENCE.

    The decision is rollover, because the two sides differ in where the turn still exists after a
    refusal: a user turn's source is ptyd's bounded ledger and is gone once retention passes it,
    while an assistant turn's source is the pane's scrollback, which the sweep re-reads — so the
    reply is re-offered rather than lost in flight. A queue would hold a second copy of something
    the pane still has and drain it into the same full file.

    "RE-OFFERED" IS NOT "RE-OFFERED FOREVER" — see the sibling test below for the bound, which is
    what turned this from a deferral into a loss and got the item carded as work.

    THIS TEST USED TO PIN THE OPPOSITE. It asserted `skipped: size_cap` three times over and said
    in its own body: "item 10 is still open — when rollover lands this assertion is what tells
    you". Rollover landed; this is the same scenario with the answer it should always have had."""
    pane = _pane(8)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_assistant_message(pane, "a first reply", source="claude", turn_pos=1)
    path = store._find_chat_file(chat)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("x" * (store._APPEND_SIZE_CAP + 1))
    out = store.append_assistant_message(pane, "the reply that does not fit",
                                         source="claude", turn_pos=2)
    assert out["appended"] is True and "skipped" not in out, (
        "the reply the cap used to eat is stored — that is the whole item")
    new_chat = out["chat_id"]
    assert new_chat != chat, "in a NEW segment"
    assert [t["text"] for t in store.read_chat(new_chat)["turns_detail"]] == \
        ["the reply that does not fit"]
    # …and the second offer of the same reply is deduped in the new segment, not appended twice.
    again = store.append_assistant_message(pane, "the reply that does not fit",
                                           source="claude", turn_pos=2)
    assert again["appended"] is False and again["skipped"] == "duplicate"
    assert store.read_chat(new_chat)["turns"] == 1


def test_the_assistant_source_is_BOUNDED_so_the_deferral_is_a_loss_not_a_wait():
    """The risk statement item 10's deferral rests on, measured instead of assumed.

    The note used to say a refused reply is re-offered "indefinitely" and that "nothing is lost in
    flight" — on the strength of 3 of 3 re-offers taken with NO intervening pane output, which is
    exactly the condition in which a bound on the source cannot show up. It is the risk statement
    that justifies deferring, so it has to be true.

    ptyd's ring is a 2 MiB FIFO evicting oldest-first (session.py:231-234), and the archive readers
    take the WHOLE ring: `capture(..., scrollback=...)` selects `render="strip"` (daemon.py:413),
    the one render path that does not truncate. So the reply is re-offered only until the pane
    emits ~2 MiB after it — permanent silent loss on a timer set by pane throughput, not a wait for
    a destination to become writable.

    THE 256 KiB `_RENDER_TAIL_BYTES` CUT IS A DIFFERENT BOUND and this test exists partly to keep
    the two apart: it applies to `render="screen"`, the visible-grid readers, and citing it here
    would state a number four times tighter than the one that governs the archive path.

    Driven against the real ring, no fake: `PtySession.__new__` gives the buffer with no fork and
    no child, so this measures ptyd's own eviction rather than a copy of it."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))
    from ptyd.daemon import _RENDER_TAIL_BYTES
    from ptyd.session import DEFAULT_RING_BYTES, PtySession

    reply = b"\n<<the assistant reply the chat refused at the cap>>\n"

    def offerable_after(extra_bytes: int) -> bool:
        s = PtySession.__new__(PtySession)
        s._ring, s._ring_cap, s._ring_seq = bytearray(), DEFAULT_RING_BYTES, 0
        s._append_ring(reply)
        if extra_bytes:
            s._append_ring(b"x" * extra_bytes)
        return reply.strip() in bytes(s._ring)

    assert offerable_after(0), "with no further output it is of course still there"
    assert offerable_after(_RENDER_TAIL_BYTES), (
        "it outlives the 256 KiB screen-render tail — that bound governs a different reader")
    assert offerable_after(DEFAULT_RING_BYTES // 2)
    assert not offerable_after(DEFAULT_RING_BYTES), (
        "and it is GONE once the pane emits a ring's worth after it — this is the sentence the "
        "deferral rests on, and 'indefinitely' was wrong")


def _break_the_roll(monkeypatch):
    """Make every rollover attempt fail for real — through the store's own except path, not by
    stubbing `_roll_chat` out. Minting is the first thing inside the roll's try block that touches
    the world, so a mint that raises exercises exactly the failure R5 describes (disk full,
    permissions) without needing a full filesystem."""
    def _boom(*a, **k):
        raise OSError("no space left on device")
    monkeypatch.setattr(store.ids, "new_chat_id", _boom)


def test_the_ROLL_FAILURE_log_is_THROTTLED_because_the_reply_is_re_offered(chatdir, monkeypatch):
    """The third appearance of one defect on this card, and I wrote this one myself in the same
    commit as the fix for the second.

    Item 8 closed it for the aggregate consumer line. Item 5's eviction warning had it, caught by
    reading my own output. And here it was live at the assistant refusal — where the comment two
    lines above it is the PROOF it is unbounded: the reply is re-offered by every sweep for as long
    as the pane is open and the chat cannot take it. Roughly 11,000 identical lines a day, per
    capped pane, forever. Measured 20 for 20 re-offers before the fix.

    ITEM 10 MOVED THE SITE BUT NOT THE ARGUMENT. The success path is silent now (the chat rolls and
    the reply is stored), and the warning survives only for a roll that FAILED — which is a
    PERSISTENT condition (a full disk stays full), so the sweep re-offers into it exactly as
    before, and the unbounded-log risk is unchanged.

    Driven through `append_assistant_message`, the function production calls."""
    import logging
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 4000)
    seen = []
    handler = logging.Handler()
    handler.emit = lambda record: seen.append(record.getMessage())
    store.log.addHandler(handler)
    try:
        pane = _pane(9)
        chat = store.chat_for_pane(pane)["chat_id"]
        store.append_assistant_message(pane, "first", source="claude", turn_pos=1)
        with open(store._find_chat_file(chat), "a", encoding="utf-8") as fh:
            fh.write("x" * 5000)
        _break_the_roll(monkeypatch)
        for _ in range(250):
            out = store.append_assistant_message(pane, "does not fit", source="claude", turn_pos=2)
            assert out["skipped"] == "size_cap", "every one of the 250 must reach the log site"
    finally:
        store.log.removeHandler(handler)
    lines = [m for m in seen if "could NOT roll" in m]
    assert 0 < len(lines) <= 4, f"{len(lines)} lines for 250 re-offers"
    assert "1 failure" in lines[0], "the first one always speaks"


def test_the_roll_failure_counter_lives_in_the_cache_that_is_already_evicted(chatdir, monkeypatch):
    """A per-chat counter in a module-level dict with nothing removing it would be Phase 5 item 6
    all over again. `_DEDUP_CACHE` is the per-chat bucket that already has an eviction path.

    The counter is `roll_failures` now, not `size_cap_refusals` (design R6): the card asked for the
    old one to be "meaningful post-rollover or removed with a stated reason", and a count of
    refusals is meaningless once the success path stops refusing. What still needs counting is the
    thing the throttle above guards."""
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 4000)
    pane = _pane(10)
    chat = store.chat_for_pane(pane)["chat_id"]
    store.append_assistant_message(pane, "first", source="claude", turn_pos=1)
    with open(store._find_chat_file(chat), "a", encoding="utf-8") as fh:
        fh.write("x" * 5000)
    _break_the_roll(monkeypatch)
    store.append_assistant_message(pane, "nope", source="claude", turn_pos=2)
    assert store._DEDUP_CACHE[chat]["roll_failures"] == 1
    assert "size_cap_refusals" not in store._DEDUP_CACHE[chat], (
        "the old name counted a thing that no longer happens — it is gone, not shadowed")
    store.dedup_evict(chat)
    assert "roll_failures" not in store._DEDUP_CACHE.get(chat, {})


def test_the_USER_path_sibling_stays_loud_on_purpose(chatdir, monkeypatch):
    """Not every unthrottled warning is the same defect. The user-path refusal fires once per SEND,
    bounded by how fast a person types, and there is no re-offer loop behind it — so it stays
    unconditional, and this records that as a decision rather than an oversight.

    THE ASSERTION IS THE COUNT, NOT THE PRESENCE OF A CALL. The first version of this test walked
    the AST for a `.warning(` node inside `append_user_message` — and throttling that call wraps it
    in an `if`, which leaves the node exactly where it was. It passed on the one change it was
    written to reject: the auditor applied the assistant throttle here and the whole 5408-test obs
    suite stayed green while a dropped human turn got 99% quieter. A name-shaped assertion can only
    tell you nobody DELETED the line.

    So it is measured, on the same instrument as the throttle test one screen above, and the two
    numbers are the decision: 250 offers is 250 lines here and <=4 there. Both drive the real
    function against a real chat that cannot take the turn, and this one fails the moment anyone
    makes them match."""
    import logging
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 4000)
    seen = []
    handler = logging.Handler()
    handler.emit = lambda record: seen.append(record.getMessage())
    store.log.addHandler(handler)
    try:
        pane = _pane(11)
        chat = store.chat_for_pane(pane)["chat_id"]
        store.append_user_message(pane, "first", source="observatory_sendbox")
        with open(store._find_chat_file(chat), "a", encoding="utf-8") as fh:
            fh.write("x" * 5000)
        _break_the_roll(monkeypatch)
        for _ in range(250):
            out = store.append_user_message(pane, "does not fit", source="observatory_sendbox")
            assert out["skipped"] == "size_cap", "every one of the 250 must reach the log site"
    finally:
        store.log.removeHandler(handler)
    lines = [m for m in seen if "could NOT roll" in m]
    assert len(lines) == 250, (
        f"{len(lines)} lines for 250 sends — the user path is throttled. That is the "
        "'consistency fix' this test exists to stop: the assistant reply is re-offered by every "
        "sweep and can be quiet, a human send happens once and cannot")

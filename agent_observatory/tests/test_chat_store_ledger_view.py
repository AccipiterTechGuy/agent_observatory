"""Direct tests for the ledger view and the two lanes it arbitrates between.

These helpers arrived with the corpus-rig work and were pinned only INDIRECTLY, by an
eight-CLI corpus replay. That was not enough twice over:

* the pin reported for ``_claim_ledger_echo`` was the wrong test — the consumer-disabled
  sabotage turns the consumer OFF, so the function never executes and passes with the hunk
  reverted. The real pin is ``test_cli_corpus_replay.py::
  test_three_streams_hold_against_the_live_corpus[opencode]``, and it is a whole-corpus
  replay, so it says nothing about WHICH property broke.
* every safety property they claim lived in prose. One of those claims was false in a way
  that deleted genuine model output (see ``test_a_reply_ending_in_an_earlier_submission_is_kept``),
  and another ("it cannot lose a turn") is true only conditionally — the condition is pinned
  below rather than left as folklore.
"""
from __future__ import annotations

import pytest

import chat_history.store as store
from observatory import config


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._LEDGER_VIEW_CACHE.clear()
    yield tmp_path
    store._LEDGER_VIEW_CACHE.clear()


CHAT_ID = "chat_20260804_100000_deadbeef"


def _write(chatdir, *turns):
    """``turns`` are ``(role, text, seq_or_None)``, written in the durable format."""
    parts = [f"---\nchat_id: {CHAT_ID}\n---\n\n"]
    for role, text, seq in turns:
        marker = f" [direct_terminal#{seq}]" if seq else (" [direct_terminal]" if role == "user" else "")
        parts.append(f"## 2026-08-04 10:00:00 Europe/Athens - {role}{marker}\n\n{text}\n\n")
    (chatdir / f"{CHAT_ID}.md").write_text("".join(parts), encoding="utf-8")


# --------------------------------------------------------------------------- the view

def test_the_view_counts_only_the_turns_that_carry_identity(chatdir):
    _write(chatdir,
           ("user", "hi", 1), ("user", "hi", 2),      # two identity-carrying turns
           ("user", "hi", None),                       # one screen-derived duplicate
           ("user", "only from the screen", None))
    view = store._ledger_view(CHAT_ID)
    assert view.ledger["hi"] == 2, "seq-less turns must not count as ledger ownership"
    assert "only from the screen" not in view.ledger
    assert view.seqs["hi"] == [1, 2]
    assert view.max_seq("hi") == 2
    assert view.max_seq("never sent") is None


def test_the_view_is_cached_until_the_file_actually_changes(chatdir, monkeypatch):
    """Steady state was ZERO transcript parses per sweep before this code existed; the first
    version added TWO per pane per sweep, uncached — 151.6 ms measured at the 8 MiB append
    cap. The cache must arm, and must not go stale when a turn is appended."""
    _write(chatdir, ("user", "hi", 1))
    reads = []
    real_read = store.read_chat
    monkeypatch.setattr(store, "read_chat", lambda cid: (reads.append(cid), real_read(cid))[1])

    store._ledger_view(CHAT_ID)
    store._ledger_view(CHAT_ID)
    store._ledger_view(CHAT_ID)
    assert len(reads) == 1, "the view re-parsed a file that had not changed"

    _write(chatdir, ("user", "hi", 1), ("user", "second", 2))
    view = store._ledger_view(CHAT_ID)
    assert len(reads) == 2, "the view served a STALE answer after the file changed"
    assert view.max_seq("second") == 2


def test_a_missing_chat_file_yields_an_empty_view_and_never_raises(chatdir):
    view = store._ledger_view(CHAT_ID)
    assert view.ledger == {} and view.seqs == {}


def test_the_view_cache_is_bounded(chatdir):
    """An unbounded per-chat dict in a long-lived process is the exact class of defect the
    card carries as outstanding Phase-5 work; this one does not join the list."""
    for n in range(store._LEDGER_VIEW_CACHE_MAX + 5):
        cid = f"chat_20260804_1000{n % 60:02d}_dead{n:04d}"
        (chatdir / f"{cid}.md").write_text(
            f"---\nchat_id: {cid}\n---\n\n"
            "## 2026-08-04 10:00:00 Europe/Athens - user [direct_terminal#1]\n\nhi\n\n",
            encoding="utf-8")
        store._ledger_view(cid)
    assert len(store._LEDGER_VIEW_CACHE) <= store._LEDGER_VIEW_CACHE_MAX


def test_a_claim_never_mutates_the_cached_view(chatdir):
    """The view is cached until the file changes, so anything a claim mutates stays mutated.

    Regression, made and caught on 2026-08-04: `_claim_ledger_echo` decremented `view.surplus`
    in place, the claim became permanent, and the next sweep over an unchanged transcript found
    the surplus already spent and let the duplicate through — the opencode sabotage went quiet,
    i.e. a guard that had stopped guarding. The claim is now a pure read, which is the
    structural version of the same guarantee, and this test holds it there.
    """
    _write(chatdir, ("user", "hi", 1), ("user", "hi", 2))
    view = store._ledger_view(CHAT_ID)
    before = (dict(view.ledger), {k: list(v) for k, v in view.seqs.items()})
    for _ in range(10):
        assert store._claim_ledger_echo(view, "hi") is True
    assert (view.ledger, view.seqs) == before, "a claim mutated the CACHED view"
    assert store._ledger_view(CHAT_ID).ledger["hi"] == 2


# ------------------------------------------------------------------- the echo claim

def test_a_text_the_ledger_owns_is_absorbed_however_often_it_is_seen():
    """THE qwen DEFECT, in one test, and the reason the cap is ABSOLUTE.

    Two narrower rules were tried and both fabricate. `(#with seq) - (#without)` ran out: one
    leaked duplicate took it to zero and the defence was off for good — measured live through
    V2 on 2026-08-04, qwen's durable chat held 678 seq-less user turns for FIVE committed
    ledger events, 366 copies of a single message. `max(0, ledger - seqless)` does not run
    away, but it writes one seq-less duplicate of every recorded turn forever. A claim that
    cannot be spent has neither failure mode.
    """
    view = store._LedgerView({"now delete snake_zq.py": 1}, {"now delete snake_zq.py": [5]})
    for _ in range(50):
        assert store._claim_ledger_echo(view, "now delete snake_zq.py") is True, \
            "the defence ran out — this is exactly how one leak became 366"


def test_the_cap_survives_duplicates_that_already_slipped_into_the_file(chatdir):
    """The same property read off a REAL transcript that already carries the damage: seq-less
    copies in the file must not weaken the claim, or a chat can never recover from one leak."""
    _write(chatdir, ("user", "say hi", 1), ("user", "say hi", None), ("user", "say hi", None))
    view = store._ledger_view(CHAT_ID)
    for _ in range(50):
        assert store._claim_ledger_echo(view, "say hi") is True


def test_a_submission_the_ledger_never_recorded_is_not_absorbed():
    """The screen lane's whole remaining job. With no ledger turn for this text at all, the
    candidate is written exactly as it was before any of this code existed."""
    view = store._LedgerView({}, {})
    assert store._claim_ledger_echo(view, "a turn only the screen saw") is False


def test_whitespace_rewrap_still_matches():
    """A CLI reflows a submission to the pane width; folding is what makes the send box's
    record and the terminal's echo reconcile instead of duplicating."""
    view = store._LedgerView({"tell me a long story": 1}, {"tell me a long story": [3]})
    assert store._claim_ledger_echo(view, "tell   me a long\n  story") is True


def test_claim_ledger_echo_absorbs_a_repeat_the_consumer_missed():
    """THE KNOWN RESIDUAL, pinned so it stays visible, and now stated at its true width.

    The chat holds a ledger turn "ok" (seq 3). The operator sends "ok" again while the consumer
    cannot record it — a ptyd retention gap, or a consumer that never catches up. The echo is
    absorbed and that submission reaches no store. This is UNCONDITIONAL for a repeated text;
    the docstring it replaces described a narrow window governed by a count, and an audit proved
    that count was identically zero, so the window never existed in production at all.

    This asserts CURRENT behaviour, not desired. Closing it needs turn identity on both lanes
    (Phase 4.1) — every text-keyed attempt fabricates instead, see the test above. If this
    starts failing, the residual is closed: delete it and the paragraph in _claim_ledger_echo.
    """
    view = store._LedgerView({"ok": 1}, {"ok": [3]})
    assert store._claim_ledger_echo(view, "ok") is True, (
        "behaviour changed: the screen echo of a repeat the consumer missed is no longer "
        "absorbed — the residual documented in _claim_ledger_echo is closed")


def test_no_transcript_the_loader_can_produce_ever_opens_a_write_allowance(chatdir):
    """The property that killed the rescue branch, asserted rather than argued.

    The branch read `max(0, ledger[k] - total[k]) > 0` -> "the consumer is behind, write it".
    `ledger` counts user turns WITH a seq and `total` counted ALL of them, so `total >= ledger`
    by construction and the allowance was identically zero: dead code guarded by one test that
    hand-built a view the loader cannot emit. This sweeps real transcripts of every shape the
    loader can see and asserts the claim is decided by OWNERSHIP alone — no arrangement of
    seq-carrying and seq-less turns makes a ledger-owned text writable.
    """
    import itertools
    for pattern in itertools.product([1, None], repeat=4):
        turns = [("user", "t", seq if seq is None else i + 1)
                 for i, seq in enumerate(pattern)]
        _write(chatdir, *turns)
        view = store._ledger_view(CHAT_ID)
        owned = any(p is not None for p in pattern)
        assert store._claim_ledger_echo(view, "t") is owned, (
            f"pattern {pattern}: a ledger-owned text became writable (or an unowned one "
            f"became absorbable) — the ownership rule is not absolute")


# ------------------------------------------------------- the swallowed-prompt trim

def _view(text, seq):
    return store._LedgerView({text: 1}, {text: [seq]})


def test_a_later_submission_glued_onto_a_reply_is_trimmed():
    """The real defect, from the opencode corpus: the NEXT prompt row repainted under the
    reply that preceded it, so one parsed block carried both."""
    view = _view("tell me a long story about a lighthouse, several paragraphs", 6)
    body = "Deleted.\n\ntell me a long story about a lighthouse, several paragraphs"
    assert store._drop_swallowed_prompt(body, view, 5) == "Deleted."


@pytest.mark.parametrize("body,seqs,after,why", [
    # EARLIER submissions — the original F3 hole.
    ("Here is the summary.\n\nok", [1], 3, "the operator said 'ok' before this reply"),
    ("Done.\n\nrun the tests", [2], 4, "an earlier instruction, quoted back"),
    ("Sure — anything else?\n\nyes", [4], 9, "'yes' was said five turns ago"),
    # LATER submissions that are NOT the very next one — the N2 hole. A repaint CLI re-prints
    # the whole conversation, so a capture routinely carries blocks that are not the latest;
    # `max_seq` answered with the HIGHEST seq for a text, so a word reused much later trimmed
    # a block repainted from far earlier.
    ("Here is the summary of the changes.\n\nok", [5], 1, "'ok' comes 4 turns later, not next"),
    ("All done.\n\nok", [2, 9], 3, "max_seq took the 9; neither 2 nor 9 is the next seq"),
    ("Understood.\n\ngo on", [7], 2, "a later submission, but not seq 3"),
])
def test_a_reply_ending_in_a_submission_that_is_not_the_next_one_is_kept(body, seqs, after, why):
    """SILENT LOSS OF MODEL OUTPUT, and the reason this function takes an anchor at all.

    The first version trimmed any tail that matched ANY submission in the session. One-word
    turns ("ok", "yes", "continue") are among the commonest things an operator sends and among
    the commonest ways a model closes a reply, so it deleted real assistant prose with no
    record. Invariant 7 cuts both ways: losing the model's words is as much a violation as
    attributing them to the operator.
    """
    tail = body.rsplit("\n\n", 1)[1]
    view = store._LedgerView({tail: len(seqs)}, {tail: list(seqs)})
    assert store._drop_swallowed_prompt(body, view, after) == body, why


def test_nothing_is_trimmed_without_an_anchor():
    """A capture whose user rows have all scrolled away gives no evidence either way. Keeping
    a polluted block is recoverable; deleting a real reply is not."""
    view = _view("tell me a story", 6)
    body = "Deleted.\n\ntell me a story"
    assert store._drop_swallowed_prompt(body, view, None) == body


def test_a_quote_inside_the_reply_is_untouched():
    """Only the TAIL is a candidate — a model quoting the operator mid-answer is ordinary."""
    view = _view("delete the file", 6)
    body = "You asked me to\n\ndelete the file\n\nand I have done so."
    assert store._drop_swallowed_prompt(body, view, 5) == body


def test_a_block_that_is_only_the_prompt_is_left_alone():
    """Trimming everything would replace a wrong attribution with an empty section."""
    view = _view("tell me a story", 6)
    assert store._drop_swallowed_prompt("tell me a story", view, 5) == "tell me a story"


def test_only_a_CONTIGUOUS_run_starting_at_the_next_seq_is_peeled():
    """Two rows glued on must be seq N+1 then N+2. A gap means they are not the prompts that
    follow this block, so nothing is trimmed rather than some of it."""
    view = store._LedgerView({"first": 1, "second": 1}, {"first": [6], "second": [9]})
    body = "Deleted.\n\nfirst\n\nsecond"
    assert store._drop_swallowed_prompt(body, view, 5) == body


def test_two_prompt_rows_swallowed_by_one_frame_are_both_trimmed():
    view = store._LedgerView({"first": 1, "second": 1}, {"first": [6], "second": [7]})
    body = "Deleted.\n\nfirst\n\nsecond"
    assert store._drop_swallowed_prompt(body, view, 5) == "Deleted."


def test_an_empty_view_never_trims():
    body = "Deleted.\n\ntell me a story"
    assert store._drop_swallowed_prompt(body, store._LedgerView({}, {}), 5) == body

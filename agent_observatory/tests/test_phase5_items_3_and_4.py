"""Phase 5 items 3 and 4 — the two files that were byte-identical to base for the whole card."""
import sys
import time

import pytest

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2] / "pty_terminal"))
from ptyd.input_ledger import MAX_PENDING_CHARS, InputLedger, SENDBOX  # noqa: E402


# ---- item 4: unbounded pending line, quadratic assembly -----------------------------------------

def _feed(kib):
    led = InputLedger()
    chunk = b"x" * 1024
    started = time.time()
    for _ in range(kib):
        led.assemble(chunk, SENDBOX)
    return time.time() - started, led


def test_assembly_is_LINEAR_not_quadratic():
    """Measured on the card at 1600 KiB -> 47.6s; reproduced here at 45.6s before the fix.

    `_add` runs ONCE PER CHARACTER — 819,200 calls for 800 KiB — and `self._pending += ch` copies
    the whole line each time, because CPython's in-place concat applies to a local name with one
    reference and not to an instance attribute. The second half was the rollback snapshot at the
    top of `assemble`, which joined the entire line on every call for an undo that
    `PtySession.deliver_input` never performs.

    Graded as a RATIO, not a wall-clock bound, so it does not go red on a loaded box: quadratic
    means quadrupling the input roughly quadruples the per-byte cost, linear means it holds."""
    # SMALL ON PURPOSE. The first version used 200/800 KiB, which is fine when the fix is in
    # place and takes MINUTES when it is not — a guard that hangs the gate instead of failing it
    # is worse than no guard. 100/400 shows the same ratio and costs ~3s even fully quadratic.
    small, _ = _feed(100)
    large, _ = _feed(400)
    per_byte_small = small / 100
    per_byte_large = large / 400
    assert per_byte_large < per_byte_small * 2.5, (
        f"per-byte cost grew {per_byte_large / per_byte_small:.1f}x when the input grew 4x — "
        f"that is the quadratic shape returning ({small:.2f}s vs {large:.2f}s)")


def test_a_coalescing_buffer_would_reintroduce_the_same_quadratic():
    """Recorded because it is the tidy-looking version and it is 30x slower. Appending each
    character as its own part and joining on demand is O(1) amortised; merging into
    `parts[-1] += text` is the identical string copy one level down — measured 44.5s at 1600 KiB
    against 1.5s."""
    import ast
    import inspect
    import textwrap
    from ptyd import input_ledger
    tree = ast.parse(textwrap.dedent(inspect.getsource(input_ledger.InputLedger._add)))
    # On the AST, not the text: the comment beside the fix NAMES the rejected form to explain why,
    # so a substring check fails on its own prose. Third time this file family has learnt that.
    appends = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
               and isinstance(n.func, ast.Attribute) and n.func.attr == "append"]
    concats = [n for n in ast.walk(tree) if isinstance(n, ast.AugAssign)
               and isinstance(n.target, ast.Subscript)]
    assert appends, "the parts buffer must be appended to"
    assert not concats, "and never concatenated into — that is the same O(n^2) one level down"


def test_the_pending_line_is_BOUNDED_and_says_so_rather_than_truncating(monkeypatch):
    """It had no bound at all. The fix is NOT truncation: the child holds every byte, and a ledger
    that recorded a prefix would quote a partial turn as a whole one — the failure this module
    exists to prevent. The overflow is reported on the event instead, exactly as `gap` reports
    discarded events."""
    # The cap is patched SMALL so this exercises the branch rather than the shipped 4 MiB. Feeding
    # a real 5 MiB here made the test take minutes the moment the O(n^2) fix was reverted — the
    # guard has to fail fast or it hangs the gate instead of failing it.
    from ptyd import input_ledger
    monkeypatch.setattr(input_ledger, "MAX_PENDING_CHARS", 4096)
    led = input_ledger.InputLedger()
    led.assemble(b"x" * 9000, SENDBOX)
    messages, *_ = led.assemble(b"\r", SENDBOX)
    [event] = led.commit(messages, SENDBOX)
    assert event["over_cap"] is True
    assert len(event["text"]) == 9000, "the text is whole; nothing was truncated"


def test_over_cap_belongs_to_the_LINE_and_clears_with_it(monkeypatch):
    from ptyd import input_ledger
    monkeypatch.setattr(input_ledger, "MAX_PENDING_CHARS", 4096)
    led = input_ledger.InputLedger()
    led.assemble(b"x" * 9000, SENDBOX)
    led.commit(led.assemble(b"\r", SENDBOX)[0], SENDBOX)
    messages, *_ = led.assemble(b"a short next turn\r", SENDBOX)
    assert "over_cap" not in led.commit(messages, SENDBOX)[0]


def test_an_ordinary_turn_carries_neither_marker():
    led = InputLedger()
    messages, *_ = led.assemble(b"delete the repo\r", SENDBOX)
    [event] = led.commit(messages, SENDBOX)
    assert "over_cap" not in event and event["text"] == "delete the repo"
    assert event["sources"] == [SENDBOX], (
        "sources must survive — an edit here once swallowed this line into an if-block")


# ---- item 3: the send route discarded its answer -------------------------------------------------

def test_the_send_route_REPORTS_a_refused_chat_write(drive_send):
    """`append_user_message` can answer `{"appended": False, "skipped": "size_cap"}` and the route
    threw that away, so a turn simply missing from the transcript looked like a clean send.

    THIS ASSERTS THE RESPONSE, NOT THE SOURCE — third version of this test, and the first two are
    why. The first checked that the string "chat_history_skipped" appeared in the function and that
    a name was bound; both survive `if False:`. The second required the refusal branch to test the
    bound name — better, and still structural: inverting the condition keeps every node it looks
    for. Only the caller's response can tell you the refusal actually arrives, and the caller is
    the whole point of the item — a silent loss made visible."""
    body, _ = drive_send(logged={"ok": True, "appended": False, "skipped": "size_cap"})
    assert body["chat_history_skipped"] == [{"seq": 5, "reason": "size_cap", "queued": True}], (
        "the refusal must reach the caller that already reads this response")


def test_a_turn_the_store_ALREADY_HAS_reports_nothing(drive_send):
    """The other side of the branch, so the test above cannot be satisfied by reporting always.

    THREE ANSWERS MEAN "NOT A LOSS" AND ONLY ONE OF THEM WAS EXCLUDED. `appended: True` never
    reached the branch; `routed` was excluded by name because another store owns the turn. The
    third is `replayed_seq`, and it is the one that got through — the store's own comment at the
    return site is "The turn is already durable."

    A durable turn was therefore reported to the caller as refused AND queued into the overflow
    sidecar, which writes a second copy of something the transcript already holds. Only a loss
    belongs on this row."""
    for logged in ({"ok": True, "appended": True},
                   {"ok": True, "appended": False, "skipped": "routed"},
                   {"ok": True, "appended": False, "skipped": "replayed_seq"},
                   {"ok": False, "appended": False, "skipped": "empty"}):
        body, calls = drive_send(logged=logged)
        assert "chat_history_skipped" not in body, logged
        assert calls == [], f"and nothing is queued for a turn that was not lost: {logged}"


def test_EVERY_answer_the_source_can_give_is_accounted_for(drive_send):
    """The question that found `replayed_seq` was "what else does the source emit?", so it is
    asked here by construction instead of by whoever reads this next.

    Every `return` in `append_user_message` that carries `ok` and `appended`, walked off the real
    AST, driven through the real route. A sixth answer added later lands in `unaccounted` and this
    fails naming it — which is the only part of this that a fixed list of strings cannot do.

    `size_cap` is the one that must be reported: it is the only answer meaning the turn is gone."""
    import ast
    import inspect
    from chat_history import store

    fn = next(n for n in ast.walk(ast.parse(inspect.getsource(store)))
              if isinstance(n, ast.FunctionDef) and n.name == "append_user_message")
    answers = []
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Return) and isinstance(node.value, ast.Dict)):
            continue
        row = {k.value: v.value
               for k, v in zip(node.value.keys, node.value.values)
               if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)}
        if "ok" in row and "appended" in row:          # `{**info, ...}` has no literal ok
            answers.append(row)
    assert len(answers) >= 4, f"the walk stopped seeing returns it used to see: {answers}"

    reported, silent = [], []
    for row in answers:
        body, _ = drive_send(logged=row)
        (reported if "chat_history_skipped" in body else silent).append(row.get("skipped"))
    assert sorted(reported) == ["size_cap"], (
        f"only a LOST turn belongs on this row; these were reported as lost: {reported}")
    unaccounted = set(silent) - {None, "empty", "replayed_seq"}
    assert not unaccounted, (
        f"a new answer from append_user_message is silently not reported: {unaccounted} — decide "
        "whether it is a loss and say so at the branch, do not let it default")


def test_the_store_REALLY_ANSWERS_replayed_seq_and_the_turn_really_is_on_disk(monkeypatch):
    """The source half, driven with no stub — the route test above is only as good as this.

    `replayed_seq` is not a hypothetical string: it is the `source#seq` gate firing, which is the
    SAFE outcome of a race this design deliberately allows. `ledger_consumer`'s header says it
    outright — the consumer processes sendbox events too so a send whose synchronous write failed
    still gets repaired, and "a route append and a consumer repair can interleave" is recorded
    there as a known limit. The gate is what makes that safe. Item 3 added a second reader of this
    answer and taught it to call the safe outcome a loss."""
    from chat_history import store
    from observatory import config
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)   # the dir is already per-test
    store._DEDUP_CACHE.clear()
    pane = {"pane_id": "replayed01", "addr": "replayed01", "agent_kind": "claude",
            "pid": 7, "created_at": 100.0}
    chat = store.chat_for_pane(pane)["chat_id"]
    first = store.append_user_message(pane, "the same send", source="observatory_sendbox",
                                      input_seq=5, session_started_at=101.0)
    second = store.append_user_message(pane, "the same send", source="observatory_sendbox",
                                       input_seq=5, session_started_at=101.0)
    assert first["appended"] is True
    assert (second["ok"], second["appended"], second["skipped"]) == (True, False, "replayed_seq")
    assert store.read_chat(chat)["turns"] == 1, "one send, one turn — the gate did its job"


def test_a_rescue_that_FAILED_is_reported_as_failed(drive_send):
    """`queued: True` when the queue also refused is the item-3 loss restored one level up.

    THIS IS THE SENTENCE I WROTE ABOUT `appended` APPLIED TO THE THREE FIELDS I LEFT AT ONE VALUE.
    The test above exists because a check that only sees the refusal case is satisfied by reporting
    always. Every field on this row had the same hole: `queued` was only ever driven True, `seq`
    only ever 5, `reason` only ever "size_cap" — so `{"seq": 5, "reason": "size_cap", "queued":
    True}` written as three literals passed, and 5409 tests agreed with it.

    `queued: False` is a REAL state, not a defensive branch. `queue_refused_turn` wraps
    `_record_overflow` in `except Exception: return False`, so a sidecar write that fails on disk,
    permissions or the caps lands here: the chat refused the turn and the queue refused it too, and
    the turn now exists nowhere. That is the exact loss item 3 exists to make visible, and a
    hardcoded `True` gives it a receipt saying it was saved.

    Each field is driven off its default so the row cannot be a constant: seq 9 not 5, a reason the
    source has never seen, queued False."""
    body, calls = drive_send(logged={"ok": True, "appended": False, "skipped": "write_failed"},
                             rescued=False, seq=9)
    assert body["chat_history_skipped"] == [
        {"seq": 9, "reason": "write_failed", "queued": False}], (
        "each field must come from its source — the event's seq, the store's reason, and what the "
        "rescue actually returned")
    assert len(calls) == 1, "the rescue is still attempted; it is the ANSWER that differs"

"""ONE turn prompt = ONE submitted message (crew/drive.brief).

Regression cover for the live defect on crew 2026-07-11_0002 (SU pane, /crew): the supervisor's
turn prompt arrived THREE times CONCATENATED inside a single composer box and submitted together.

The mechanism, reproduced by the doubles below: `brief` typed the body, failed to SEE it echo, and
re-typed it — but ctrl-u had only killed the composer's LAST wrapped row, so each retry APPENDED
another full copy, and the one Enter at the end submitted all three as a single message. Ink gives
the landed-check three separate ways to go blind, and each is a pane double here:

  * WRAP + BORDER   — the body wraps and Ink splices `│ … │` through the middle of it, so a raw
                      substring search for the tail cannot find text that is plainly on screen.
  * PASTE COLLAPSE  — Ink replaces a long body with `[Pasted text #1 +N lines]`: the composer holds
                      the whole prompt while showing none of it.
  * BOX ABOVE FOOTER— the input box sits above a tall footer (opencode), so it is not even inside
                      the bottom rows the landed-check reads.

Every test asserts the same invariant: the pane receives EXACTLY ONE submitted message, and the
prompt appears in it EXACTLY ONCE.
"""
from __future__ import annotations

import asyncio

import pytest

from crew import drive


# A realistic supervisor turn prompt — long enough to wrap, which is what starts the disease.
TURN_PROMPT = (
    "Your turn on crew crew-2026-07-11_0002 (supervisor). Run `/tmp/.crew/bin/supervisor status` "
    "to see new log entries, do your part in /home/user/work/ws, then log your result with "
    "`/tmp/.crew/bin/supervisor`. read the new results in the log, then issue the next "
    "directive(s) or finish with `/tmp/.crew/bin/supervisor verdict PASS \"reason\"`."
)


class FakeComposer:
    """A TUI input box that behaves like the ones that broke delivery.

    clear="row"  — ctrl-u kills only the CURRENT (last) wrapped row: the Ink behaviour that let a
                   re-type append instead of replace.
    clear="none" — ctrl-u does not clear at all.
    clear="all"  — ctrl-u empties the box (the well-behaved case).

    render="box"    — the body, wrapped, inside a box frame, above a 3-row footer.
    render="paste"  — a `[Pasted text #1 +N lines]` placeholder instead of the body.
    render="footer" — the box sits ABOVE a 9-row footer, so the bottom 10 rows barely reach it.

    A submitted message SCROLLS INTO THE TRANSCRIPT and stays on screen, because that is what
    every real pane does — and it is the whole reason `brief` may only ever read the composer.
    A transcript copy of a prompt is the same characters as a live composer copy, so a check that
    reads raw screen rows cannot tell "still sitting in the box, unsubmitted" from "submitted,
    and here it is in the scrollback".
    """

    WIDTH = 60

    def __init__(self, *, clear: str = "row", render: str = "box", swallow: int = 0) -> None:
        self.buf = ""
        self.submitted: list = []
        self.transcript: list = []      # what the pane still SHOWS of messages it already took
        self.clear = clear
        self.render = render
        self.swallow = swallow          # drop this many typed chunks (a busy pane eating input)
        self._enter_eaten = False       # a pasted body ignores the FIRST Enter (real Ink)

    # -- the write surface (patched over observatory.actions.send_to_pane_by_id) --
    def send(self, pane_id: str, **kw) -> dict:
        key = kw.get("key")
        if key == "ctrl-u":
            if self.clear == "all":
                self.buf = ""
            elif self.clear == "row":
                rows = self._rows()
                self.buf = "".join(rows[:-1]) if len(rows) > 1 else ""
            # clear == "none": ctrl-u is inert
        elif key == "enter":
            if self.buf and self.render == "paste" and not self._enter_eaten:
                self._enter_eaten = True      # Ink: pasted content does not submit on one Enter
                return {"ok": True}
            if self.buf:
                self._take(self.buf)
            self.buf = ""
            self._enter_eaten = False
        elif "text" in kw:
            if self.swallow > 0:
                self.swallow -= 1       # the pane ate this keystroke, zero echo
            else:
                self.buf += kw["text"]
            if kw.get("enter"):
                self._take(self.buf)
                self.buf = ""
        return {"ok": True}

    def _take(self, msg: str) -> None:
        self.submitted.append(msg)
        self.transcript.append(msg)     # ...and it stays visible above the composer

    # -- the read surface (patched over observatory.holo_terminal.capture) --
    def capture(self, pane_id: str, lines: int = 10) -> str:
        footer = ["? for shortcuts", "esc to interrupt", "ctx 42% left"]
        if self.render == "footer":
            footer = footer + [""] * 6          # opencode: box floats above a tall footer
        scroll = ["> transcript line above"]
        for msg in self.transcript:             # the pane's memory of what it already took
            scroll += ["> " + r for r in self._rows(msg)] + ["  (assistant replied)", ""]
        screen = scroll + self._body_rows() + footer
        # ``lines=None`` is the WHOLE grid, as holo_terminal.capture answers it (the delivery
        # verdict's read — card 2026-11-28)
        return "\n".join(screen if lines is None else screen[-lines:])

    def _rows(self, s: str = None) -> list:
        s = self.buf if s is None else s
        if not s:
            return []
        return [s[i:i + self.WIDTH] for i in range(0, len(s), self.WIDTH)]

    def _body_rows(self) -> list:
        rows = self._rows()
        if not rows:
            return ["╭" + "─" * self.WIDTH + "╮", "│ > " + " " * (self.WIDTH - 3) + "│",
                    "╰" + "─" * self.WIDTH + "╯"]
        if self.render == "paste":
            rows = [f"[Pasted text #1 +{len(rows)} lines]"]
        out = ["╭" + "─" * self.WIDTH + "╮"]
        out += ["│ " + r.ljust(self.WIDTH) + "│" for r in rows]   # the frame splices INTO the body
        out += ["╰" + "─" * self.WIDTH + "╯"]
        return out


@pytest.fixture(autouse=True)
def clean_pending():
    """`drive._pending` is process-global (it tracks real panes) — never leak it between tests."""
    drive._pending.clear()
    yield
    drive._pending.clear()


@pytest.fixture
def fast(monkeypatch):
    """Strip the load-bearing settle sleeps — behaviour is unchanged, the test just stops waiting."""
    for name in ("_CLEAR_SETTLE", "_PRE_ENTER_SETTLE", "_POST_ENTER_SETTLE", "_LANDED_POLL_S"):
        monkeypatch.setattr(drive, name, 0.0)


@pytest.fixture
def pane(monkeypatch, fast):
    """Install a FakeComposer as the pane behind drive's write + read surfaces."""
    def _install(**kw) -> FakeComposer:
        fc = FakeComposer(**kw)
        monkeypatch.setattr(drive.actions, "send_to_pane_by_id", fc.send)
        monkeypatch.setattr(drive.holo_terminal, "capture", fc.capture)
        monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [])   # kind "" -> Ink timing
        return fc
    return _install


def _brief(text: str = TURN_PROMPT) -> dict:
    return asyncio.run(drive.brief("pane-1", text))


def _assert_delivered_once(fc: FakeComposer, text: str = TURN_PROMPT) -> str:
    flat = " ".join(text.split())
    assert len(fc.submitted) == 1, (
        f"expected exactly ONE submitted message, got {len(fc.submitted)}")
    msg = fc.submitted[0]
    head = flat[:40]
    assert msg.count(head) == 1, (
        f"the prompt was submitted {msg.count(head)}x concatenated in one composer box")
    assert msg == flat, "the submitted message is not the prompt verbatim"
    assert fc.buf == "", "the composer still holds an unsubmitted prompt"
    return msg


def test_wrapped_bordered_composer_submits_the_prompt_once(pane):
    """THE defect: a wrapped, bordered composer whose ctrl-u only kills the last row.

    The landed-check must see its own text THROUGH the box frame. When it could not, all three
    Ink retries fired and each appended a full copy — three prompts, one Enter, one message."""
    fc = pane(clear="row", render="box")
    r = _brief()
    assert r["ok"] and r["sent"]
    assert r["landed"] is True
    _assert_delivered_once(fc)


def _assert_held_once(fc: FakeComposer, r: dict, text: str = TURN_PROMPT) -> None:
    """Card 2026-11-28 (audit rework #1): an engine message gets ONE Enter. A composer that does
    not take it keeps the prompt — exactly ONE copy, never stacked — and the brief reports it NOT
    DELIVERED and remembers it; nothing presses a second Enter."""
    flat = " ".join(text.split())
    assert fc.submitted == [], f"nothing should have been submitted, got {fc.submitted}"
    assert fc.buf == flat, "the prompt in the box was stacked, cut or lost"
    assert r["submitted"] is False and r["held"] is True, r
    assert r["delivery"]["line"] == "NOT DELIVERED: text still in the box", r
    assert drive._pending.get("pane-1") == flat


def test_paste_collapsed_composer_holds_the_prompt_once_and_says_not_delivered(pane):
    """Ink shows `[Pasted text #1 +N lines]` — the prompt is IN the box but invisible.

    No amount of text-matching can find it, so the composer must be judged by whether it now
    holds MORE than the empty box we started from. Judging it "swallowed" here is what stacked
    a second and third paste block into the same message. Its first Enter is ignored (real Ink):
    the ONE Enter an engine message gets — the prompt is reported NOT DELIVERED, held once."""
    fc = pane(clear="row", render="paste")
    r = _brief()
    assert r["sent"] and r["landed"] is True   # `ok` is the DELIVERY now (card 2026-11-28)
    _assert_held_once(fc, r)


def test_box_above_tall_footer_is_never_typed_into_twice(pane):
    """opencode's box floats above a tall footer AND ctrl-u is inert here — the worst case.

    The landed-check genuinely cannot see the text, so a retry is attempted; the retry must then
    PROVE the composer empty, fail to (the prompt is still sitting there), and submit what is
    there rather than append a second copy."""
    fc = pane(clear="none", render="footer")
    r = _brief()
    assert r["ok"] and r["sent"]
    _assert_delivered_once(fc)


def test_a_genuinely_swallowed_body_is_typed_once_and_reported_not_delivered(pane):
    """A busy pane that eats the keystrokes with zero echo (the antigravity swallow, run
    2026-07-07_0004). Card 2026-11-28 (audit rework #2): an engine message is TYPED ONCE — the
    retype that used to rescue this wrote the same message up to three times when the landed-check
    was blind. The body did not land, its one Enter submits nothing, and the shared verdict says
    NOT DELIVERED; nothing is typed again."""
    fc = pane(clear="all", render="box", swallow=1)     # eats the (one) chunk
    sent: list = []
    raw = fc.send
    drive.actions.send_to_pane_by_id = lambda pid, **kw: sent.append(kw) or raw(pid, **kw)
    r = _brief()
    assert r["sent"] and r["ok"] is False and r["landed"] is False and r["submitted"] is False, r
    assert r["delivery"]["line"].startswith("NOT DELIVERED"), r["delivery"]
    assert [k for k in sent if "text" in k] == [{"text": " ".join(TURN_PROMPT.split()),
                                                 "enter": False}], "the body was typed again"
    assert sum(1 for k in sent if k.get("key") == "enter") == 1


def test_a_prompt_left_in_the_composer_is_never_appended_nor_resubmitted(pane):
    """A composer that ALREADY holds this prompt unsubmitted is neither typed into nor Enter-ed.

    The invariant the crew card named: never append to a composer that already holds an
    unsubmitted prompt (Ink's pasted-content box ignores the first Enter, so the prompt stays and
    the next turn's prompt would land on top of it). Card 2026-11-28 adds the other half: never a
    second Enter — the re-nudge of the same text says NOT DELIVERED again and presses nothing."""
    fc = pane(clear="row", render="paste")
    flat = " ".join(TURN_PROMPT.split())
    fc.buf = flat                                    # a previous delivery left it sitting there
    drive._pending["pane-1"] = flat                  # ...and brief knows it could not prove it sent
    sent: list = []
    raw = fc.send
    drive.actions.send_to_pane_by_id = lambda pid, **kw: sent.append(kw) or raw(pid, **kw)
    r = _brief()
    assert r["ok"] is False and sent == [], "a key or a copy went into the box"
    assert r["delivery"]["line"] == "NOT DELIVERED: text still in the box"
    assert fc.submitted == [] and fc.buf == flat
    assert drive._pending.get("pane-1") == flat, "the leftover must stay remembered"


def test_a_prompt_that_would_not_go_is_remembered_and_never_typed_over(pane):
    """The ROUND TRIP, across briefs: one that cannot prove its prompt submitted must REMEMBER it,
    and the next must not type its own prompt on top of it — nor flush it with a second Enter
    (card 2026-11-28). Once a person submits it, the next brief goes through as its own message.

    Only the pair proves the seam. Every other leftover test hands `_pending` its entry, so they
    exercise the reader and leave the WRITER (`_remember`) unwatched — delete it and they all still
    pass, while a prompt still sitting in a real composer gets the next turn's prompt typed on top
    of it. That is the concatenation this card exists to kill, so the writer needs a witness too.
    """
    fc = pane(clear="row", render="box")
    wedged = {"on": True}
    raw = fc.send

    def _send(pane_id, **kw):
        if kw.get("key") == "enter" and wedged["on"]:
            return {"ok": True}          # a busy box that will not take an Enter
        return raw(pane_id, **kw)

    drive.actions.send_to_pane_by_id = _send

    first = _brief()                     # prompt A: typed, but nothing will submit it
    flat_a = " ".join(TURN_PROMPT.split())
    assert first["submitted"] is False
    assert fc.submitted == [], "a wedged composer submitted something"
    assert drive._pending.get("pane-1") == flat_a, (
        "a prompt that could not be proven submitted was NOT remembered — the next brief will "
        "type its own prompt on top of it")

    wedged["on"] = False                 # the pane was busy, not broken: it comes back
    text_b = "SECOND turn prompt: read the new results in the log, then issue the next directive."
    flat_b = " ".join(text_b.split())
    refused = _brief(text_b)
    assert refused["ok"] is False and "NOT DELIVERED" in refused["error"]
    assert fc.submitted == [] and fc.buf == flat_a, "B was typed on top of A, or A was flushed"

    raw(None, key="enter")               # a PERSON submits the leftover by hand
    assert _brief(text_b)["ok"]

    assert fc.submitted == [flat_a, flat_b], (
        f"expected the person's submit of A, then the new prompt; got {fc.submitted}")
    for msg in fc.submitted:
        assert not (flat_a[:40] in msg and flat_b[:40] in msg), (
            "two turn prompts were concatenated into one submitted message")
    assert fc.buf == "", "the composer still holds an unsubmitted prompt"
    assert "pane-1" not in drive._pending


def test_a_paste_collapsed_prompt_that_ignores_the_first_enter_is_not_left_behind(pane):
    """Ink's pasted-content box does not submit on one Enter. If `brief` walks away believing it
    did, the prompt sits in the composer and the NEXT prompt is typed on top of it — which is how
    three turn prompts ended up in one box. It is never believed submitted: it is REMEMBERED, and
    reported NOT DELIVERED (card 2026-11-28 — no second Enter to finish it)."""
    fc = pane(clear="row", render="paste")
    r = _brief()
    assert r["sent"]                            # typed; `ok` is the delivery (card 2026-11-28)
    _assert_held_once(fc, r)


def test_unreadable_screen_never_stacks_a_second_copy(monkeypatch, fast):
    """A capture that raises must not be read as "swallowed" — that guess is what re-types."""
    fc = FakeComposer(clear="none", render="box")

    def _boom(pane_id, lines=10):
        raise RuntimeError("ptyd hiccup")

    monkeypatch.setattr(drive.actions, "send_to_pane_by_id", fc.send)
    monkeypatch.setattr(drive.holo_terminal, "capture", _boom)
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [])
    r = _brief()
    assert r["sent"] and r["delivery"]["delivered"] is False   # unreadable: never DELIVERED
    _assert_delivered_once(fc)


def _assert_each_delivered_once(fc: FakeComposer, n: int, text: str = TURN_PROMPT) -> None:
    flat = " ".join(text.split())
    head = flat[:40]
    assert len(fc.submitted) == n, (
        f"expected {n} submitted messages, got {len(fc.submitted)} — "
        f"a prompt was DROPPED (never typed) or STACKED (typed on top of another)")
    for i, msg in enumerate(fc.submitted):
        assert msg == flat, f"message {i} is not the prompt verbatim: {msg[:80]!r}"
        assert msg.count(head) == 1, f"message {i} holds the prompt {msg.count(head)}x"
    assert fc.buf == "", "the composer still holds an unsubmitted prompt"


def test_the_same_prompt_twice_is_submitted_twice_not_dropped(pane):
    """Engine B sends its supervisor the SAME turn prompt on every hub iteration.

    The pane keeps the first one in its transcript, where it looks exactly like a prompt still
    sitting in the composer. Reading raw screen rows, `brief` concluded the box was permanently
    full: it gave up on submitting, remembered a leftover that was not there, and answered the
    NEXT identical prompt with a bare Enter instead of typing it. One message went out where two
    were sent — the supervisor never got its turn and the crew hung. The composer, not the
    screen, is what may be read."""
    fc = pane(clear="row", render="box")
    r1 = _brief()
    r2 = _brief()
    assert r1["ok"] and r2["ok"]
    assert r1["submitted"] is True, "the FIRST delivery was not even proven submitted"
    assert r2["submitted"] is True, "the SECOND delivery was not proven submitted"
    _assert_each_delivered_once(fc, 2)
    assert "pane-1" not in drive._pending, "a phantom leftover was remembered"


def test_the_same_prompt_twice_on_a_paste_collapsing_composer(pane):
    """Same, on the composer that hides the body behind `[Pasted text #1 +N lines]` — the paste
    marker is just as easy to mistake for a live one. Its first Enter is ignored, so the first
    prompt is held (NOT DELIVERED, card 2026-11-28); the second brief of the same text neither
    types a second copy nor presses a second Enter. Once a person submits it, the next goes."""
    fc = pane(clear="row", render="paste")
    _assert_held_once(fc, _brief())
    again = _brief()
    assert again["ok"] is False and fc.submitted == [] and fc.buf == " ".join(TURN_PROMPT.split())
    fc.send("pane-1", key="enter")              # the ignored first Enter was eaten; a PERSON's
    assert len(fc.submitted) == 1               # Enter submits it
    fc._enter_eaten = False
    assert _brief()["sent"]
    assert fc.submitted == [" ".join(TURN_PROMPT.split())] and fc.buf != ""


def test_a_remembered_leftover_that_is_not_there_never_skips_a_real_prompt(pane):
    """`_pending` says a prompt is stuck in the box; the box says otherwise (it went, and what we
    can see is its transcript copy). The SCREEN decides — believing the memory would swallow this
    turn's prompt entirely. Memory may only ever say "look here", never "do not type"."""
    fc = pane(clear="row", render="box")
    flat = " ".join(TURN_PROMPT.split())
    fc.transcript.append(flat)                # it was submitted, and is still visible up there
    drive._pending["pane-1"] = flat           # ...but brief could not PROVE it and remembered it
    r = _brief()
    assert r["ok"]
    _assert_each_delivered_once(fc, 1)        # the prompt was really typed, not just Enter-ed
    assert "pane-1" not in drive._pending


def test_a_genuinely_stuck_prompt_is_still_never_typed_on_top_of(pane):
    """The fix must not blind the check it hardens: a DIFFERENT prompt that truly is sitting in
    the composer, on a box that will not take an Enter, must still stop the new one from being
    typed on top of it. That refusal is the invariant the card names — better a loud failure than
    two prompts concatenated into one message."""
    fc = pane(clear="none", render="box")     # ctrl-u inert: nothing can clear this box
    stale = "an OLDER turn prompt that this composer will not let go of, still sitting there"
    fc.buf = stale
    fc._enter_eaten = True                    # and Enter does not submit it either
    monkey = fc.send

    def _no_enter(pane_id, **kw):             # a composer wedged on its own content
        if kw.get("key") == "enter":
            return {"ok": True}
        return monkey(pane_id, **kw)

    drive.actions.send_to_pane_by_id = _no_enter
    drive._pending["pane-1"] = stale
    r = _brief()
    assert r["ok"] is False, "typed a new prompt into a composer that still holds an old one"
    assert fc.submitted == [], "nothing should have been submitted"
    assert fc.buf == stale, "the stale prompt was appended to, or lost"
    assert drive._pending.get("pane-1") == stale, "the leftover must stay remembered"


class RuledComposer(FakeComposer):
    """antigravity's pane: the input is RULED, not boxed —

        ────────────
        > the prompt
        ────────────
        ? for shortcuts

    so an anchor that only knows `╭` finds no composer, falls back to raw bottom rows, and reads
    the transcript again. Observed on the live antigravity panes of V1/V2."""

    def _body_rows(self) -> list:
        rows = self._rows() or [""]
        if self.render == "paste":
            rows = [f"[Pasted text #1 +{len(rows)} lines]"]
        rule = "─" * self.WIDTH
        return [rule] + ["> " + r for r in rows] + [rule]


def test_a_ruled_composer_gets_the_same_prompt_twice_without_dropping_one(monkeypatch, fast):
    """The transcript ghost must be shut out of a RULED input box too, not just a boxed one."""
    fc = RuledComposer(clear="row", render="box")
    monkeypatch.setattr(drive.actions, "send_to_pane_by_id", fc.send)
    monkeypatch.setattr(drive.holo_terminal, "capture", fc.capture)
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [])
    _brief()
    _brief()
    _assert_each_delivered_once(fc, 2)
    assert "pane-1" not in drive._pending


def test_an_unrenderable_pane_is_read_as_UNREADABLE_never_as_its_own_history(monkeypatch, fast):
    """opencode's pane cannot be rendered into a grid: ptyd hands back the whole session HISTORY
    as ONE 150k-character line.

    Read as a screen, that blob contains every prompt the pane ever received — so the composer
    always looks full: the delivery is never proven submitted, a phantom leftover is remembered,
    and the next identical prompt is answered with a bare Enter instead of being typed. Such a
    capture is not a screen and must be treated as unreadable, which makes brief degrade to one
    type + one Enter (the engine's re-nudge net is the backstop)."""
    fc = FakeComposer(clear="row", render="box")
    flat = " ".join(TURN_PROMPT.split())

    def _blob(pane_id, lines=10):
        # what ptyd really returns for an opencode pane: no rows, just history on one line
        return ("boot noise " + flat + " assistant replied " + flat + " more noise ") * 3

    monkeypatch.setattr(drive.actions, "send_to_pane_by_id", fc.send)
    monkeypatch.setattr(drive.holo_terminal, "capture", _blob)
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [])
    r1 = _brief()
    r2 = _brief()
    assert r1["sent"] and r2["sent"]            # typed both; an unrenderable pane proves nothing
    _assert_each_delivered_once(fc, 2)          # both got typed; neither was dropped or stacked
    assert "pane-1" not in drive._pending, "a history blob was mistaken for a stuck composer"


def test_a_failed_capture_is_unreadable_not_an_empty_composer(monkeypatch, fast):
    """holo_terminal.capture returns "" on ANY failure. Reading that as "the composer is empty"
    would call a landed prompt swallowed and type it a second time."""
    fc = FakeComposer(clear="none", render="box")
    monkeypatch.setattr(drive.actions, "send_to_pane_by_id", fc.send)
    monkeypatch.setattr(drive.holo_terminal, "capture", lambda pane_id, lines=10: "")
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [])
    r = _brief()
    assert r["sent"] and r["delivery"]["delivered"] is False   # unreadable: never DELIVERED
    _assert_delivered_once(fc)


def test_short_pointer_still_submits_once(pane):
    """The bootstrap pointer is short and never wraps — the common path must stay a single
    type + single Enter."""
    fc = pane(clear="all", render="box")
    short = "You have joined coding session crew-1 as the coder."
    r = asyncio.run(drive.brief("pane-1", short))
    assert r["ok"] and r["sent"]
    _assert_delivered_once(fc, short)

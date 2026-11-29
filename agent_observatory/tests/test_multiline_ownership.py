"""THE qwen FABRICATION, reproduced offline and pinned — a multi-line send leaking its own rows.

WHAT THIS IS. On 2026-08-04 a live qwen pane through V2 produced a durable chat holding **534
user turns for 5 committed ledger events** (and, an hour earlier, 683 for 4). The 490-screen
corpus gate was GREEN for qwen through all of it. That gap — the offline harness cannot see the
worst defect the live path produces — is the thing this file closes, because a corpus that cannot
express a defect cannot be evidence against it.

THE MECHANISM, isolated one variable at a time (each arm below runs the production sweep
``runtime.loops._archive_chat_history_once`` over the real qwen parser, the real ptyd
``InputLedger`` and the real ledger consumer, exactly as ``scripts/cli_shape_rig.py`` wires them):

    MULTILINE   is any submission multi-line — a bracketed paste, or a Modified Enter? The ledger
                commits ONE event whose text is ``"PASTE_ONE\\nPASTE_TWO"``. The CLI paints only
                the FIRST row. An ownership test on the whole text says "the ledger never saw
                this" about ``"PASTE_ONE"``, so the screen lane writes it — every sweep, forever.
    RING        does the capture honour ``scrollback=``? ``runtime/loops.py`` passes
                ``config.LIVE_PANE_SCROLLBACK`` for the kinds enumerated in
                ``docs/architecture/CAPTURE_PATH_AND_TEARING.md`` — which selects the STRIP
                render, the whole ring, the value being inert. Deeper scrollback
                means more repaints of the same conversation visible at once, so one sweep emits
                many copies of the un-owned row. This is the AMPLIFIER, not the cause.
    REPEAT      is the same text sent twice? Not implicated — it is clean in every arm.

Measured against the pre-fix store, and the reason the corpus never caught it: MULTILINE=False is
green at ANY ring depth or cadence, and the shipped ``PROTOCOL`` (``cli_shape_rig.py``) is six
single-line texts. The corpus was not weakly checked; it was missing the ingredient.

    frames/step  ring_cap   sends  user_turns  SEQ-LESS   <- before the fix, and the ring_cap
                                                              column is HISTORY: that knob is
                                                              gone, the ring is never trimmed
              4       400       5          19        14
             20       400       5         224       219
             40      2000       5         856       851

856 fabricated turns for 5 sends, offline and deterministic — the live 534 sits inside that
bracket, and the fabricated texts are the same strings. After the fix every arm is 0.

THE FIX these tests pin lives in ``chat_history/store.py``: ``_line_runs`` indexes the contiguous
line runs of every multi-line submission the ledger owns, and ``_LedgerView.owned_by_ledger``
consults them. See ``_LEDGER_PART_MIN_CHARS`` for the one deliberate limit.

SAFETY. Entirely offline: no ptyd, no V1, no V2, no port. The screen chrome is copied verbatim
from a real qwen corpus frame so the real parser sees real qwen furniture; only the conversation
rows are the protocol under test.
"""
from __future__ import annotations

import asyncio
import collections
import gzip
import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

import chat_history.store as store

_OBS = Path(__file__).resolve().parents[1]
_CORPUS_GZ = _OBS / "tests" / "fixtures" / "cli_corpus" / "qwen.corpus.json.gz"

SBOX = "say SBOX_qwen_4417"
REPEAT = "say REPEAT_qwen_4417"
PASTE = "PASTE_ONE_4417\nPASTE_TWO_4417"
MENTER = "reply with only the token QQ4417ZZ\nand now also say BETA4417"


@pytest.fixture(scope="module")
def rig():
    spec = importlib.util.spec_from_file_location(
        "cli_shape_rig_multiline", _OBS / "scripts" / "cli_shape_rig.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop(spec.name, None)


@pytest.fixture(scope="module")
def corpus():
    if not _CORPUS_GZ.exists():
        pytest.skip(f"no packed qwen corpus at {_CORPUS_GZ}")
    return json.loads(gzip.decompress(_CORPUS_GZ.read_bytes()).decode())


def _protocol(multiline: bool):
    """``[(door, ledger_text, prompt_rows_painted, reply_row)]``.

    With ``multiline`` off, the SAME two texts are sent as ordinary single-line turns, so the
    only difference between the arms is whether the ledger's event text has a newline in it.
    """
    steps = [("sendbox", SBOX, [SBOX], "SBOX_qwen_4417"),
             ("terminal", REPEAT, [REPEAT], "REPEAT_qwen_4417"),
             ("terminal", REPEAT, [REPEAT], "REPEAT_qwen_4417")]
    if multiline:
        # The CLI paints only the FIRST row of a bracketed paste, which is exactly what the live
        # qwen chat shows: 40 turns of 'PASTE_ONE_4417' while the ledger holds both lines.
        steps.append(("paste", PASTE, ["PASTE_ONE_4417"], "PASTE_TWO_4417 received"))
        steps.append(("paste", MENTER, ["reply with only the token QQ4417ZZ"], "QQ4417ZZ"))
    else:
        steps.append(("terminal", "PASTE_ONE_4417", ["PASTE_ONE_4417"], "PASTE_TWO_4417 received"))
        steps.append(("terminal", "reply with only the token QQ4417ZZ",
                      ["reply with only the token QQ4417ZZ"], "QQ4417ZZ"))
    return steps


def _sweep(rig, corpus, *, multiline: bool, ring: bool,
           frames_per_step: int = 4) -> dict:
    #: NO ring_cap knob. It defaulted to None (production) after the tail cap came out, and a
    #: sweep still flagged the branch: keeping the capability is what let the wrong model be the
    #: default for as long as it was. The table above was measured with it and stays as history.
    """One full replay. Returns ``{sends, users, seqless, top}``."""
    real_screen = corpus["screens"][8].splitlines()
    banner, footer = real_screen[:9], real_screen[-5:]
    steps = _protocol(multiline)

    def repaint(upto):
        rows = list(banner)
        for _door, _text, prompt_rows, reply in steps[:upto]:
            rows.extend("  > " + r for r in prompt_rows)
            rows.extend(["", "  ◆ " + reply, ""])
        rows.extend(footer)
        return rows[-43:]

    scratch = Path(tempfile.mkdtemp(prefix="multiline-own-"))
    m = rig._mods(scratch)
    ident = dict(corpus["manifest"]["identity"])
    pane_id = ident["pane_id"]
    saved = (m.holo.list_panes_rich, m.holo.capture, m.chat.resolve_pane, m.holo.list_panes)
    guard = rig._config_restored(m.config).__enter__()
    state = {"turns": 0, "history": []}

    def capture(addr, scrollback=None, **kw):
        """Production's capture, modelled on the FUNCTION and not on a comment.

        ``scrollback is None``, not ``not scrollback``: the real ``capture`` tests
        ``scrollback is not None`` to choose the strip render and never reads the value, so ``0``
        — which is falsy — selects the ring exactly like ``400`` does. The falsy form is the shape
        ``test_capture_scrollback_semantics`` was written to forbid, and it was still here, one
        file over, after the commit that added that test.

        No tail cap either, for the same reason: the strip render is the WHOLE ring. The
        ``ring_cap`` knob is gone rather than defaulted off — an audit measured that it engaged at
        BOTH call sites (~860 rows kept to 400, ~4,300 kept to 2,000), so with it set NEITHER arm
        modelled what ships, and a capability that is only wrong is not worth a default.
        """
        vis = repaint(state["turns"])
        if not ring or scrollback is None:
            return "\n".join(vis)
        rows = [r for frame in state["history"] for r in frame] + vis
        return "\n".join(rows)

    try:
        m.config.CHAT_HISTORY_DIR = scratch / "chat_history"
        m.config.CODE_HISTORY_DIR = scratch / "code_history"
        m.config.TOOL_CALLS_DIR = scratch / "tool_calls"
        m.config.CHAT_HISTORY_ARCHIVE_KINDS = ("qwen",)
        m.config.CHAT_HISTORY_ASSISTANT_SOURCES = ("qwen",)
        m.config.CHAT_HISTORY_LEDGER_CONSUMER_ENABLED = True
        pane_row = {"pane_id": pane_id, "addr": pane_id, "agent_kind": "qwen", "command": "qwen",
                    "pid": ident.get("pid"), "created_at": ident.get("process_start_time"),
                    "cwd": ident.get("cwd")}
        m.holo.list_panes_rich = lambda: [dict(pane_row)]
        m.holo.capture = capture
        m.chat.resolve_pane = lambda pid: dict(ident)
        m.holo.list_panes = lambda: [{"pane_id": pane_id, "addr": pane_id}]

        sys.path.insert(0, str(_OBS.parent / "pty_terminal"))
        try:
            from ptyd.input_ledger import InputLedger, is_human
        finally:
            sys.path.remove(str(_OBS.parent / "pty_terminal"))
        from api.pane_actions import api_pane_send

        ledger = rig.CorpusLedger(
            InputLedger, is_human,
            ident.get("process_start_time") or ident.get("created_at"))
        m.ptyd.input, m.ptyd.input_log = ledger.input, ledger.input_log
        for cache in (m.consumer._instance_memo, m.consumer._error_streaks,
                      m.consumer._error_last, m.consumer._overflow_warned):
            cache.clear()

        for idx, (door, text, _rows, _reply) in enumerate(steps):
            if door == "sendbox":
                asyncio.run(api_pane_send(pane_id, {"pane_id": pane_id, "text": text}))
                asyncio.run(api_pane_send(pane_id, {"pane_id": pane_id, "key": "enter"}))
            elif door == "paste":
                # A bracketed paste is ONE submission with a newline in it (invariant 4).
                ledger.input(None, ("\x1b[200~" + text + "\x1b[201~").encode(),
                             source="direct_terminal")
                ledger.input(None, b"\r", source="direct_terminal")
            else:
                ledger.submit_terminal(text)
            state["turns"] = idx + 1
            for _ in range(frames_per_step):
                state["history"].append(repaint(state["turns"]))
                m.loops._archive_watch.clear()
                m.loops._archive_chat_history_once()

        cid = m.chat.lookup_chat_id(ident)
        rec = m.chat.read_chat(cid) if cid else None
        users = [t for t in (rec or {}).get("turns_detail") or [] if t["role"] == "user"]
        seqless = [t for t in users if t.get("input_seq") is None]
        top = collections.Counter(
            " ".join((t["text"] or "").split()) for t in seqless).most_common(3)
        return {"sends": len(ledger.submitted), "users": len(users),
                "seqless": len(seqless), "top": top}
    finally:
        (m.holo.list_panes_rich, m.holo.capture,
         m.chat.resolve_pane, m.holo.list_panes) = saved
        guard.__exit__()
        shutil.rmtree(scratch, ignore_errors=True)


# ----------------------------------------------------------------- the unit the fix turns on

def test_a_single_line_submission_has_no_parts():
    """Nothing here may widen ownership for the ordinary case, which is nearly every turn."""
    assert store._line_runs("now delete snake_zq.py") == []
    assert store._line_runs("") == []
    assert store._line_runs("   ") == []


def test_the_line_runs_of_a_paste_are_every_contiguous_run_but_not_the_whole():
    runs = store._line_runs("PASTE_ONE_4417\nPASTE_TWO_4417")
    assert store._ws_fold("PASTE_ONE_4417") in runs
    assert store._ws_fold("PASTE_TWO_4417") in runs
    assert store._ws_fold("PASTE_ONE_4417 PASTE_TWO_4417") not in runs, \
        "the whole submission is owned by `ledger`; duplicating it in `parts` hides which is which"


def test_the_index_is_linear_in_the_size_of_the_paste(chatdir_view):
    """THE COST BOUND, executed. Every other test here uses a TWO-LINE paste, and that is exactly
    why the first implementation shipped: it enumerated all n(n+1)/2 contiguous runs, each O(n) to
    build, so it was O(n^3) in the paste's row count and nothing in the suite could see it.

    Measured on the production path — one pasted turn in the chat, then one ``_ledger_view``:

           rows      before        after
            100      503 ms      0.10 ms
            200    4,020 ms      0.17 ms
            300   14,081 ms      0.24 ms      (178 MB of strings, vs 0.01 MB)

    The live sweep fires every ~8 s, so the 300-row case made ONE view build take 14 seconds, and
    pasting a file into a coding CLI is ordinary use. The assertions below are deliberately loose
    — this is a complexity gate, not a benchmark — but the pre-fix code misses them by 4 orders of
    magnitude, so a loose bound is enough and will not flake on a busy machine.
    """
    import time

    counts = {}
    for rows in (100, 300):
        text = "\n".join(f"line {i:04d} of a pasted code block here" for i in range(rows))
        start = time.perf_counter()
        parts = store._line_runs(text)
        elapsed = time.perf_counter() - start
        counts[rows] = len(parts)
        assert elapsed < 0.5, (
            f"{rows} rows took {elapsed * 1000:.0f} ms to index — the run enumeration is "
            f"super-linear again; a paste is one sweep's work, not fourteen seconds of it")
        assert sum(len(p) for p in parts) < 2_000_000, (
            f"{rows} rows produced {sum(len(p) for p in parts) / 1e6:.1f} MB of index strings, "
            f"and the view CACHE holds up to {store._LEDGER_VIEW_CACHE_MAX} of these")
    # Linear, not quadratic: tripling the rows must not multiply the parts by ~9.
    assert counts[300] < counts[100] * 4, (
        f"parts grew from {counts[100]} to {counts[300]} for 3x the rows — that is not linear")


def test_an_over_long_submission_records_what_it_could_not_index(chatdir_view):
    """The ceiling must be VISIBLE. Rows past ``_LEDGER_PART_MAX`` are unindexed, so their screen
    echoes can be written as separate turns — a duplicate the operator can see and report. A
    transcript that quietly stopped defending itself is the failure that cannot be reported."""
    rows = store._LEDGER_PART_MAX + 50
    text = "\n".join(f"line {i:05d} of a very large pasted file" for i in range(rows))
    parts = store._line_runs(text)
    assert len(parts) <= store._LEDGER_PART_MAX + 2 * store._LEDGER_PART_WINDOW
    view = store._LedgerView({"whole": 1}, {}, {p: "whole" for p in parts}, 50)
    assert view.unindexed_rows == 50, "the view must carry what the index dropped"
    assert store._LedgerView({}, {}).unindexed_rows == 0


def test_a_short_row_of_a_paste_never_claims_a_later_standalone_turn():
    """The one deliberate limit. A paste beginning "ok" must not silently absorb every later
    "ok" the operator sends — one-word turns are among the commonest there are."""
    runs = store._line_runs("ok\nnow do the thing properly")
    assert store._ws_fold("ok") not in runs
    assert store._ws_fold("now do the thing properly") in runs


def test_the_view_owns_the_rows_of_a_multiline_submission(chatdir_view):
    view = store._LedgerView({}, {}, {store._ws_fold("PASTE_ONE_4417"): "whole"})
    assert view.owned_by_ledger("PASTE_ONE_4417") is True
    assert view.owned_by_ledger("PASTE_ONE_4417 ") is True          # folded
    assert view.owned_by_ledger("something else entirely") is False


@pytest.fixture
def chatdir_view(tmp_path, monkeypatch):
    from observatory import config
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._LEDGER_VIEW_CACHE.clear()
    yield tmp_path
    store._LEDGER_VIEW_CACHE.clear()


# ------------------------------------------------------------------- the whole-chain replay

def test_a_multiline_send_does_not_fabricate_turns(rig, corpus):
    """THE REGRESSION. Five sends in, five user turns out, none of them seq-less."""
    out = _sweep(rig, corpus, multiline=True, ring=False)
    assert out["sends"] == 5
    assert out["seqless"] == 0, (
        f"a multi-line submission leaked its own rows back as {out['seqless']} seq-less user "
        f"turns: {out['top']} — this is the live qwen defect (534 turns for 5 events)")
    assert out["users"] == 5


def test_the_scrollback_ring_amplifies_nothing_when_ownership_is_right(rig, corpus):
    """The ring is the amplifier, so it is the arm that turns a leak from 6 turns into hundreds.
    Production passes ``scrollback=LIVE_PANE_SCROLLBACK`` for the kinds enumerated in
    ``docs/architecture/CAPTURE_PATH_AND_TEARING.md`` — the strip
    render of the whole ring, not a 400-row window; the number is inert — so
    this arm — not the visible-screen one — is the configuration that actually ships."""
    out = _sweep(rig, corpus, multiline=True, ring=True)
    assert out["seqless"] == 0, (
        f"{out['seqless']} fabricated turns with the scrollback ring on: {out['top']}")
    assert out["users"] == 5


def test_the_fabrication_scales_with_neither_cadence_nor_scrollback_depth(rig, corpus):
    """Depth arm. With ``_line_runs`` reverted at runtime this exact configuration produces 459
    seq-less turns for 5 sends — re-measured 2026-08-06 after the tail cap came out; it was 369
    with the ring capped at 2,000, and uncapped is both deeper and the shape that ships. (851 at
    frames=40/ring=2000 is the older, capped figure and stays as history.) It is kept deep on
    purpose: a partial fix that merely reduced the count would pass the two arms above and fail
    here."""
    # No ring_cap: uncapped is BOTH production-shaped and deeper than the 2,000 this used to
    # pass (~4,300 rows at frames=20), so the arm gets strictly harder by becoming honest.
    out = _sweep(rig, corpus, multiline=True, ring=True, frames_per_step=20)
    assert out["seqless"] == 0, (
        f"{out['seqless']} fabricated turns at depth: {out['top']}")
    assert out["users"] == 5


def test_the_same_texts_sent_single_line_were_always_clean(rig, corpus):
    """The control that identifies the cause. Same texts, same cadence, same ring — sent as
    ordinary single-line turns. This arm was green BEFORE the fix too, which is precisely why
    the six-single-line-step corpus could never catch the defect."""
    out = _sweep(rig, corpus, multiline=False, ring=True)
    assert out["seqless"] == 0
    assert out["users"] == out["sends"] == 5


# ------------------------------------------------- the ASSISTANT lane: swallowed operator turns

#: THE FOUR LIVE FABRICATIONS, verbatim from `chat_20260804_140155_5e939fac.md` — a real qwen pane
#: through V2 on 2026-08-04. Each is an ASSISTANT section that carried the operator's own
#: submission, which invariant 7 forbids, and which `_drop_swallowed_prompt` failed to trim for a
#: DIFFERENT reason in each case. The fifth entry is the control: a section that looks identical
#: to a checker but is the model's genuine echo of the paste, and must survive untouched.
#:
#: `◆` and the U+FE0E after it are qwen's own reply marker, kept so these are the real strings.
_SWALLOWED = [
    ("repeated submission — the anchor was its own last seq",
     "◆︎ REPEAT_qwen_4417\n\nsay REPEAT_qwen_4417", "say REPEAT_qwen_4417"),
    ("row 2 of a paste, plus a zero-width space",
     "◆︎ REPEAT_qwen_4417\nPASTE_TWO_4417 ​", "PASTE_TWO_4417"),
    ("whole submission after a part-rendered paste left the anchor stale",
     "◆︎ PASTE_ONE_4417\nPASTE_TWO_4417\n\nreply with only the token PC7781XX",
     "reply with only the token PC7781XX"),
    ("row 2 of a Modified-Enter submission, plus a zero-width space",
     "◆︎ PC7781XX\nand now also say BETA4417 ​", "and now also say BETA4417"),
]


@pytest.fixture
def qwen_live_view():
    """The exact `_LedgerView` that qwen pane's six committed events produce."""
    seqs = {
        "say SBOX_qwen_4417": [1],
        "say REPEAT_qwen_4417": [2, 3],          # THE REPEAT — two seqs for one text
        "PASTE_ONE_4417 PASTE_TWO_4417": [4],
        "reply with only the token PC7781XX": [5],
        "reply with only the token QQ4417ZZ and now also say BETA4417": [6],
    }
    parts = {}
    for whole, raw in (("PASTE_ONE_4417 PASTE_TWO_4417", "PASTE_ONE_4417\nPASTE_TWO_4417"),
                       ("reply with only the token QQ4417ZZ and now also say BETA4417",
                        "reply with only the token QQ4417ZZ\nand now also say BETA4417")):
        for part in store._line_runs(raw):
            parts.setdefault(part, whole)
    return store._LedgerView({k: len(v) for k, v in seqs.items()}, dict(seqs), parts)


@pytest.mark.parametrize("why, body, operator_text", _SWALLOWED,
                         ids=["repeated-anchor", "paste-row", "stale-anchor", "me-row"])
def test_an_operator_submission_is_trimmed_out_of_an_assistant_section(
        qwen_live_view, why, body, operator_text):
    """Invariant 7, in the direction that puts words in the operator's mouth."""
    trimmed = None
    for anchor in range(0, 8):
        out = store._drop_swallowed_prompt(body, qwen_live_view, anchor)
        if out != body:
            trimmed = out
            break
    assert trimmed is not None, f"{why}: nothing was trimmed at any anchor"
    assert store._ws_fold(operator_text) not in store._ws_fold(trimmed), (
        f"{why}: the operator's submission is still inside the model's section:\n  {trimmed!r}")


def test_the_models_own_echo_of_a_paste_is_never_trimmed(qwen_live_view):
    """THE SAFETY PROPERTY, and it is why part-aware trimming needed its own guard.

    A CLI that echoes a bracketed paste back renders it as sent — two rows, in order — and the
    last of those rows IS a row the ledger owns. Peeling it deletes half a genuine reply, the
    silent model-output loss this function has already been fixed for twice. It is told apart
    from the glued case by what the HEAD is: another row of the same submission (echo) versus the
    previous reply (glued). Both shapes appeared in ONE live transcript, four sections apart.
    """
    echo = "◆︎ PASTE_ONE_4417\nPASTE_TWO_4417"
    for anchor in [None] + list(range(0, 8)):
        assert store._drop_swallowed_prompt(echo, qwen_live_view, anchor) == echo, (
            f"the model's own echo of the paste was trimmed at anchor {anchor}")


def test_an_invisible_character_cannot_defeat_ledger_identity():
    """One U+200B defeated every ownership test in the store. `str.split()` does not treat the
    zero-width characters as whitespace, so a CLI that pads a row with one made an owned text
    unrecognisable — measured live on two qwen assistant sections."""
    assert store._ws_fold("and now also say BETA4417 ​") == "and now also say BETA4417"
    assert store._ws_fold("hi️ there") == "hi there"
    assert store._ws_fold("a​b") == "ab"
    # Visible furniture must SURVIVE the fold — it distinguishes real content.
    assert "█" in store._ws_fold("█ QQ4417ZZ")


def test_the_anchor_walks_forward_through_a_repeated_submissions_seqs(qwen_live_view):
    """`max_seq` answered with the HIGHEST seq, so a repeated submission anchored on its own last
    one and the trim then looked for a seq that does not exist. `seqs_for` exposes them all and
    the walk takes the next unconsumed one."""
    assert qwen_live_view.seqs_for("say REPEAT_qwen_4417") == (2, 3)
    assert qwen_live_view.max_seq("say REPEAT_qwen_4417") == 3
    # A line run resolves to its whole submission's seqs — `max_seq` returns None for these.
    assert qwen_live_view.seqs_for("PASTE_TWO_4417") == (4,)
    assert qwen_live_view.max_seq("PASTE_TWO_4417") is None
    assert qwen_live_view.seqs_for("nothing anyone sent") == ()


# ------------------------------------------------ the IDENTITY lane must not be rewritten

def _chat_with_one_user_turn(chatdir, marker: str, text: str) -> str:
    cid = "chat_20260804_150000_deadbeef"
    (chatdir / "chat_history").mkdir(parents=True, exist_ok=True)
    (chatdir / "chat_history" / f"{cid}.md").write_text(
        f"---\nchat_id: {cid}\n---\n\n"
        f"## 2026-08-04 15:00:00 Europe/Athens - user{marker}\n\n{text}\n\n",
        encoding="utf-8")
    return cid


def test_a_ledger_owned_turn_is_never_rewritten_from_the_screen(chatdir_view):
    """THE FIDELITY BREAK, live on opencode 2026-08-04, and it cost SEVEN fabricated turns.

    opencode paints a busy badge onto the prompt row it is still working on. The sweep saw
    ``say REPEAT_opencode_4417 QUEUED`` — a strict extension of the real turn — and the
    half-rendered-completion path rewrote the body of a section the LEDGER CONSUMER had written
    from the committed input event. The durable ``direct_terminal#2`` then disagreed with ptyd's
    ledger event 2: a fidelity break in the one lane the whole consumer architecture exists to
    trust.

    The damage compounds, which is why this is not merely a wrong string. Ownership is keyed on
    the CHAT's text, so once the stored turn read ``… QUEUED``,
    ``owned_by_ledger('say REPEAT_opencode_4417')`` was FALSE, the absolute cap stopped absorbing
    the clean screen echo, and it was written again as a new seq-less turn — three copies of one
    message, seven fabrications across the transcript, from one polluted string.
    """
    cid = _chat_with_one_user_turn(chatdir_view, " [direct_terminal#2]",
                                   "say REPEAT_opencode_4417")
    assert store._complete_last_user_section(cid, "say REPEAT_opencode_4417 QUEUED") is False
    body = (chatdir_view / "chat_history" / f"{cid}.md").read_text(encoding="utf-8")
    assert "QUEUED" not in body, "the screen overwrote a turn the ledger owns"
    assert "say REPEAT_opencode_4417" in body


def test_a_sendbox_turn_is_never_rewritten_from_the_screen(chatdir_view):
    """Same rule through the other identity-carrying door: the send box recorded the exact bytes
    the operator submitted, so the terminal's rendering of them is never an improvement."""
    cid = _chat_with_one_user_turn(chatdir_view, " [observatory_sendbox#1]", "hello from the box")
    assert store._complete_last_user_section(cid, "hello from the box QUEUED") is False


def test_the_screen_lanes_own_half_rendered_fragment_still_completes(chatdir_view):
    """The path must keep working for what it was written for. A seq-less section is the screen
    lane's own fragment — nothing else knows the turn — so a strict extension still finishes it
    in place rather than leaving the operator's one message stored twice."""
    cid = _chat_with_one_user_turn(chatdir_view, " [direct_terminal]", "and then rest")
    assert store._complete_last_user_section(cid, "and then restart the service") is True
    body = (chatdir_view / "chat_history" / f"{cid}.md").read_text(encoding="utf-8")
    assert "and then restart the service" in body
    assert body.count("## 2026-08-04 15:00:00") == 1, "the completion appended instead of replacing"


def test_ownership_survives_the_pollution_that_caused_the_seven_fabrications(chatdir_view):
    """The downstream half, asserted directly: as long as the stored turn keeps the ledger's own
    text, the screen echo of it is absorbed. This is what the seven fabrications were made of."""
    view = store._LedgerView({store._ws_fold("say REPEAT_opencode_4417"): 1},
                             {store._ws_fold("say REPEAT_opencode_4417"): [2]})
    assert store._claim_ledger_echo(view, "say REPEAT_opencode_4417") is True
    # …and what it looked like once the badge had been written into the stored turn.
    polluted = store._LedgerView({store._ws_fold("say REPEAT_opencode_4417 QUEUED"): 1},
                                 {store._ws_fold("say REPEAT_opencode_4417 QUEUED"): [2]})
    assert store._claim_ledger_echo(polluted, "say REPEAT_opencode_4417") is False, (
        "premise check: a polluted stored turn is exactly why the clean echo was written again")


# --- acceptance item 8a, found live: a WRAPPED prompt is not owned by the ledger that holds it ---

def test_a_wrapped_prompt_row_is_NOT_owned_by_the_ledger_entry_it_came_from():
    """OPEN DEFECT, measured by the 8a journey on 2026-08-08 — pinned, not fixed.

    THEY ARE TWO DIFFERENT DEFECTS AND I FIRST RECORDED THEM AS ONE. Both rows are 90 characters
    and both are seq-less, which is what made them look alike. Measured against the ledger entry
    they came from:

      qwen      a CLEAN PREFIX of the 132-character entry — `led.startswith(row)` is True. A
                genuine wrap fragment: one logical line painted across rows, first row read alone.
      opencode  NOT a prefix. It shares the first 73 characters and then diverges — the story
                prompt's head SPLICED to `SBOX_opencode_441`, a marker from an EARLIER turn. Two
                different texts merged into one row.

    Only qwen's is the wrap-fragment defect this test is named for. opencode's is worse in kind: it
    attributes to the operator a sentence they never typed in that form, assembled out of two
    turns. A prefix rule fixes qwen and does nothing for opencode, so "2 of 8 CLIs share one
    defect" — which is what I reported and what this docstring used to say — would have sent the
    fix at half the problem while reading as if it covered both.

    The mechanism is here rather than in any CLI's extractor: `_LedgerView` folds on TEXT, so the
    90-character row and the 132-character ledger entry are different keys and the screen lane is
    never told the ledger already owns that turn.

    THE MECHANISM, located 2026-08-09 — start here rather than at the symptom. `_line_runs` is what
    indexes the fragments of a submission a repaint can paint, and its first act is
    `text.splitlines()` with `if n < 2: return []`. Its docstring states the assumption outright:
    "A single-line submission has no parts — it is matched whole." That is true of the LEDGER's
    text and false of what the SCREEN paints: the terminal wraps one logical line into rows the
    sweep then reads as separate content. Measured: `_line_runs(<the 132-char prompt>)` returns
    `[]`, so nothing about that submission is indexed at all and the 90-char row can match nothing.
    (This sentence used to open "at 122 columns" — the RIG's width, in a description of LIVE
    behaviour, and refuted by the very measurement it introduces: 122 columns wraps a 132-character
    prompt into 122 and 10, not 90. The width survey below is the record; do not put a number back
    into this sentence.)

    WHY THE OBVIOUS FIX IS UNSAFE, and the constraint any real one needs. Absorbing "a screen row
    that is a prefix of a ledger entry" would swallow a short message that genuinely prefixes a
    longer one — the operator sends `hello`, the ledger loses it to retention, and a later
    `hello world` absorbs the screen's `hello`. That is a DELETION, and this card's standing
    fail-safe is that a leak is visible and recoverable while a deletion is neither. This class has
    already reverted `surplus` and `rescue` for the milder failure of fabricating.

    The constraint that makes it decidable: a row can only be a wrap fragment if the entry it came
    from was LONGER THAN THE PANE WIDTH — a submission shorter than the wrap point cannot have been
    painted across two rows. So the rule needs the capture width, which the view is not currently
    given. That is the missing input, and it is why this is a design change rather than a
    one-line predicate.

    AND THE WIDTH IS NOT MERELY UNPLUMBED — MEASURED 2026-08-09, none of the three widths in reach
    reconciles with the rows we actually recorded, so "plumb the capture width through" is not a
    design that can be built as written:

      config.PANE_SPAWN_COLS   300   the SOUND value — `ws.py` restores the PTY to it on detach and
                                     `holo_terminal` says a replay is written for it — and nowhere
                                     near a boundary that produces a 90-character row.
      the rig's replay width   122   what `cli_shape_rig` renders at; also not 90.
      pane row `pane_width`      —   the LIVE size, and `holo_terminal.py:463-471` calls reading it
                                     "a real corruption": a viewed tile shrinks the real PTY to its
                                     own box, so while a tile is attached the live width IS the
                                     shrunk width. It is therefore not the width the row was
                                     painted at, and it changes under a viewer who is not typing.

    Both recorded rows are 90 characters, and 90 is none of those. The boundary was set by whatever
    the tile happened to be sized to at paint time, which is recorded NOWHERE and is unstable by
    construction. So a real fix needs either (a) the width captured ALONGSIDE the row, at the moment
    of the sweep, or (b) a discriminator that does not use width at all. Anyone who builds (a) off
    `pane_width` will silently key the rule to a viewer's window size.

    CLOSED for the wrap half: `owned_by_ledger` now absorbs a row that is a long prefix of a
    longer ledger entry. opencode's spliced row is closed beside it, by the compositional rule
    in `_spliced_from_ledger` — width-free, because the survey above is what rules a width-keyed
    fix out; the tests for it sit next to this one."""
    full = ("write me roughly 300 words of continuous prose about a lighthouse keeper who collects "
            "rainwater. plain paragraphs, no lists, no code")
    assert len(full) == 132, len(full)
    first_row = full[:90]
    view = store._LedgerView({store._ws_fold(full): 1}, {}, {})
    assert view.owned_by_ledger(full) is True, "the whole submission is owned, as it must be"
    assert view.owned_by_ledger(first_row) is True, (
        "a wrapped prompt's first row belongs to the ledger entry it came from")


# --- the opencode half: a row SPLICED out of two ledger turns ---

#: the two ledger entries the live row was assembled from, and the row itself — the story
#: prompt's 73-character head merged to the 17-character residue of the EARLIER send-box turn.
_SPLICE_FULL = ("write me roughly 300 words of continuous prose about a lighthouse keeper who "
                "collects rainwater. plain paragraphs, no lists, no code")
_SPLICE_EARLIER = "say SBOX_opencode_4417"
_SPLICE_ROW = _SPLICE_FULL[:73] + "SBOX_opencode_441"


def test_a_SPLICED_row_is_owned_by_the_two_ledger_entries_it_was_built_from():
    """CLOSED 2026-08-09 — the opencode half of the 8a finding, open until now.

    The row is NOT a prefix of the ledger entry it came from: it shares 73 characters with the
    story prompt and then diverges into the earlier turn's marker, so the wrap rule returned
    False and the sweep wrote the operator a sentence they never typed. The rule that owns it
    is compositional — head prefix of ONE entry, tail quoted from a DIFFERENT one — which is
    what the measured row is: 73 characters of head, 17 of tail, both above the floors the
    module already calibrated (60 and 8)."""
    assert len(_SPLICE_ROW) == 90, f"the measured row: {len(_SPLICE_ROW)} chars"
    assert _SPLICE_ROW[73:] in _SPLICE_EARLIER and not _SPLICE_FULL.startswith(_SPLICE_ROW), (
        "fixture check: not a prefix, tail verbatim in the earlier turn")
    view = store._LedgerView(
        {store._ws_fold(_SPLICE_FULL): 1, store._ws_fold(_SPLICE_EARLIER): 1}, {}, {})
    assert view.owned_by_ledger(_SPLICE_ROW) is True


def test_the_splice_rule_REFUSES_a_shared_prefix_whose_tail_is_the_operators_own():
    """The deletion side. An edited resend shares a long prefix with the original AND DIVERGES
    into new text — exactly the splice row's shape minus its one load-bearing fact: the tail is
    quoted from another ledger turn. The operator's own new ending appears in none, so the row
    stays a real turn. Refusing is the visible duplicate; taking it would be the deletion."""
    edited = _SPLICE_FULL[:73] + "windmills this time. two paragraphs, no lists"
    view = store._LedgerView({store._ws_fold(_SPLICE_FULL): 1}, {}, {})
    assert view.owned_by_ledger(edited) is False, (
        "a genuine resend with a new ending must not be absorbed as a splice")


def test_the_splice_rule_REFUSES_a_tail_too_short_to_identify_anything():
    """A 4-character tail is a substring of almost any longer turn, so the tail carries the
    parts floor — below it the compositional proof says nothing."""
    short_tail = _SPLICE_FULL[:73] + "4417"
    assert "4417" in _SPLICE_EARLIER
    view = store._LedgerView(
        {store._ws_fold(_SPLICE_FULL): 1, store._ws_fold(_SPLICE_EARLIER): 1}, {}, {})
    assert view.owned_by_ledger(short_tail) is False


def test_the_splice_rule_needs_a_SECOND_entry_for_the_tail():
    """The artifact is TWO turns merged into one row; a prefix of an entry continued with
    another slice of that SAME entry is not it, and refusing keeps the visible duplicate."""
    whole = "ab" * 60                                   # 120 chars, periodic
    row = whole[:73] + whole[10:27]
    view = store._LedgerView({store._ws_fold(whole): 1}, {}, {})
    assert view.owned_by_ledger(row) is False


def test_the_wrap_rule_REFUSES_a_short_message_that_prefixes_a_longer_one():
    """The deletion this rule must never cause, and the reason for the floor.

    Absorbing means NOT writing, so a wrong absorb deletes an operator turn — worse, by this
    module's standing fail-safe, than the fabrication it fixes. The dangerous shape is a SHORT
    message that genuinely prefixes a longer one: `ok` before `ok, ship it`.

    THE FLOOR MOVES THAT BOUNDARY; IT DOES NOT REMOVE IT, and the first version of this docstring
    claimed otherwise — "keeps that impossible rather than merely unlikely" — while the commit
    message beside it said "implausible rather than impossible". The commit was right and the test
    was wrong, and the test is what the next reader believes. Measured: 58 chars refused, 60
    absorbed. Above the floor a genuine message IS absorbed, and
    `test_a_long_genuine_prefix_IS_absorbed_and_that_is_an_accepted_loss` pins that."""
    longer = "ok, ship it when the tests are green and the gate has been run alone twice over"
    view = store._LedgerView({store._ws_fold(longer): 1}, {}, {})
    for short in ("ok", "ok, ship it", "ok, ship it when the tests are green"):
        assert view.owned_by_ledger(short) is False, (
            f"{short!r} is {len(short)} chars and genuinely prefixes a longer submission — "
            "absorbing it would delete a real turn")
    assert view.owned_by_ledger(longer) is True


def test_the_wrap_rule_does_not_absorb_a_row_of_a_DIFFERENT_submission():
    """Anti-overreach: prefix-of-something-longer, not merely long."""
    view = store._LedgerView({store._ws_fold("a" * 200): 1}, {}, {})
    assert view.owned_by_ledger("b" * 90) is False
    assert view.owned_by_ledger("a" * 90) is True, "a genuine prefix of the entry"


def test_a_long_genuine_prefix_IS_absorbed_and_that_is_an_accepted_loss():
    """RESIDUAL PIN — asserts CURRENT behaviour, not desired. If this starts failing, the residual
    is closed and this test should go.

    The wrap rule's safety argument names two conjuncts: a 60+ character exact prefix AND that
    message's own ledger entry being gone. I called the conjunction implausible. The FIRST conjunct
    is not: send a prompt, press up-arrow, append a clause, send again — that is ordinary terminal
    history editing and it produces long exact prefixes routinely. So the protection is carried
    almost entirely by the second conjunct, which is the pre-existing residual already pinned by
    `test_claim_ledger_echo_absorbs_a_repeat_the_consumer_missed`.

    The behaviour is defensible — it is the same trade this module already accepts — but this
    module PINS its accepted losses rather than arguing them, and the two tests added with the wrap
    rule both pin the safe side. This is the one that records what the rule knowingly takes."""
    first = "please review the attached diff and tell me whether the routing change is safe"
    assert len(first) >= store._LEDGER_WRAP_MIN_CHARS, (
        f"the fixture must sit ABOVE the floor to pin anything: {len(first)} chars")
    longer = first + " to merge"
    view = store._LedgerView({store._ws_fold(longer): 1}, {}, {})
    assert view.owned_by_ledger(first) is True, (
        "a genuine 78-character turn, absorbed because it exactly prefixes a longer submission "
        "whose entry survived while its own did not — the loss this rule accepts")


# --- the 2026-08-11 auditor pair: the counter-chromed first row, and the 59-char tail row ---
#
# Run 2026-08-10_0002 rework: the auditor's independent opencode leg completed 4/4 with axes
# 3/3 · 261/261 and still came back DIVERGENT — two seq-less user turns, both the story
# prompt's own composer rows:
#
#   "write me roughly 300 words of continuous prose about a lighthouse keeper 7,988 tokens who "
#   "who collects rainwater. plain paragraphs, no lists, no code"
#
# The first is the prompt's head with opencode's token counter glued INSIDE the terminal row —
# not a prefix (the counter breaks it), not a splice (the tail "7,988 tokens who " is in no
# ledger entry). The second is the entry's verbatim tail from offset 73, at 59 characters ONE
# under the wrap floor. Neither rule could see either row; the sweep wrote both as turns.

_AUDIT_HEAD_ROW = ("write me roughly 300 words of continuous prose about a lighthouse keeper "
                   "7,988 tokens who ")
_AUDIT_TAIL_ROW = "who collects rainwater. plain paragraphs, no lists, no code"


def test_the_auditor_pair_is_the_story_prompt_with_chrome_and_a_split():
    """Fixture sanity: stripped of the counter, the two measured rows ARE the prompt.

    If this fails the fixtures drifted from the measurement and the two tests below pin
    nothing."""
    stripped = store._screen_key(_AUDIT_HEAD_ROW)
    assert _SPLICE_FULL.startswith(stripped), "the chromed row is the prompt's clean head"
    assert _SPLICE_FULL[73:] == _AUDIT_TAIL_ROW, "the tail row is the prompt from offset 73"
    assert len(_AUDIT_TAIL_ROW) == 59, "one under the wrap floor — the gap that leaked"
    assert store._LEDGER_CONTAIN_MIN_CHARS <= len(_AUDIT_TAIL_ROW) < store._LEDGER_WRAP_MIN_CHARS


def test_a_composer_row_with_the_token_counter_glued_in_is_owned():
    """The counter is chrome, not keystrokes: strip it and the wrap rule sees the clean head."""
    view = store._LedgerView({store._ws_fold(_SPLICE_FULL): 1}, {}, {})
    assert view.owned_by_ledger(_AUDIT_HEAD_ROW) is True, (
        "the 77-character head was written as a seq-less turn because 13 characters of "
        "composer chrome broke the prefix — the strip is what the sweep owes the screen lane")


def test_the_59_char_tail_row_is_owned_as_a_verbatim_contained_row():
    """The wrap rule sees first rows; a later row is an interior slice of the entry."""
    view = store._LedgerView({store._ws_fold(_SPLICE_FULL): 1}, {}, {})
    assert view.owned_by_ledger(_AUDIT_TAIL_ROW) is True, (
        "the entry's own 59-character tail, one under the wrap floor — verbatim containment "
        "carries its own floor for exactly this row")


def test_the_contain_rule_REFUSES_a_short_message_contained_in_a_longer_one():
    """The deletion side, and the reason for the second floor. A genuine short reply that
    quotes a fragment of the earlier prompt — 'no lists, no code' is verbatim inside the
    story prompt — is a real turn. Absorbing it would delete it."""
    view = store._LedgerView({store._ws_fold(_SPLICE_FULL): 1}, {}, {})
    for short in ("no lists, no code", "who collects rainwater", "plain paragraphs"):
        assert short in _SPLICE_FULL and len(short) < store._LEDGER_CONTAIN_MIN_CHARS
        assert view.owned_by_ledger(short) is False, (
            f"{short!r} is a genuine {len(short)}-char message that happens to be contained "
            "in a longer submission — under the floor it must stay a turn")


def test_the_contain_rule_REFUSES_text_merely_OVERLAPPING_an_entry():
    """Containment is VERBATIM, not resemblance: an edited resend shares long runs with the
    original and diverges — the divergent text is the operator's own and stays a turn."""
    edited = _SPLICE_FULL[:60] + "windmills instead. plain paragraphs, no lists, no code at all"
    assert edited not in _SPLICE_FULL and len(edited) >= store._LEDGER_CONTAIN_MIN_CHARS
    view = store._LedgerView({store._ws_fold(_SPLICE_FULL): 1}, {}, {})
    assert view.owned_by_ledger(edited) is False


def test_a_long_genuine_CONTAINED_message_IS_absorbed_and_that_is_an_accepted_loss():
    """RESIDUAL PIN — asserts CURRENT behaviour, not desired. If this starts failing, the
    residual is closed and this test should go.

    The operator quotes two full sentences of the spec back as their own message — 72 verbatim
    characters from the middle of the earlier submission — and the consumer loses that turn's
    ledger entry while keeping the spec's. The contain rule absorbs the quotation: the turn
    vanishes from the record. Same accepted-loss structure as the prefix rule's pin above,
    with a first conjunct no history-editing gesture produces for free."""
    spec = ("the migration runs in two phases. the first phase copies the ledger rows and "
            "rebuilds the index. the second phase swaps the readers over.")
    quote = spec[24:96]
    assert len(quote) >= store._LEDGER_CONTAIN_MIN_CHARS and quote in spec
    view = store._LedgerView({store._ws_fold(spec): 1}, {}, {})
    assert view.owned_by_ledger(quote) is True, (
        "a genuine 72-character quotation, absorbed because it is verbatim inside an earlier "
        "submission whose entry survived while its own did not — the loss this rule accepts")


def test_the_counter_strip_never_touches_the_LEDGER_side():
    """An operator who TYPES '7,988 tokens' keeps the turn, byte-faithful. The strip runs on
    the screen key only: the whole match below is the ledger's verbatim text answering the
    sweep's verbatim echo, and a stripped question cannot manufacture a match that the
    operator's actual words do not already make."""
    typed = "we burned 7,988 tokens on that retry and it still failed"
    view = store._LedgerView({store._ws_fold(typed): 1}, {}, {})
    assert view.owned_by_ledger(typed) is True, "the operator's own words, owned whole"
    assert view.owned_by_ledger("we burned on that retry and it still failed") is False, (
        "the strip removed the counter from the SCREEN copy — it must not then bind to the "
        "verbatim turn as if the operator had never typed the number")
    other = store._LedgerView({store._ws_fold("how many tokens should this take"): 1}, {}, {})
    assert other.owned_by_ledger("tokens") is False, (
        "'tokens' with no count is not chrome — and six chars is under every floor")

#: The longer submission whose ledger entry SURVIVES; every victim below is one of its prefixes.
#: Chosen so `_ws_fold` is a no-op on every prefix taken from it — see the length assertion in the
#: walk, which is what makes each id's number the number that actually reaches a floor.
_BOUNDARY_SUBMISSION = ("please review the attached diff and tell me whether the routing change "
                        "is safe to merge before the release goes out this evening")


@pytest.mark.parametrize("victim_len,owned", [(48, False), (49, False), (50, False),
                                              (51, False), (58, False), (59, False),
                                              (60, True), (61, True), (70, True)])
def test_the_absorbed_boundary_walked_character_by_character(victim_len, owned):
    """THE MEASUREMENT THE RECORD CARRIES, PINNED SO IT STOPS BEING SOMEBODY'S RECOLLECTION.

    The shape is the one the floor exists to bound: a genuine operator message that is an EXACT
    PREFIX of a longer submission whose ledger entry survived while the victim's own aged out.
    58, 59 -> written; 60, 61, 70 -> swallowed, which is the record's walk
    (PLAN_VALIDATED.md:2823-2830) and this file's own. 48/49/50/51 extend it downward, because
    the boundary briefly MOVED to 50 and nothing named the move — see
    `test_containment_does_NOT_claim_a_PREFIX_shaped_row`.

    READ `owned` AS THE OUTCOME, NOT AS A PASS MARK. `owned=True` means the sweep does NOT write
    the row — so on a genuine turn it is a DELETION, and the True rows are the loss this module
    knowingly accepts (`test_a_long_genuine_prefix_IS_absorbed_and_that_is_an_accepted_loss`
    argues it). The False rows are the protection.

    The fold length is asserted per case because the floors apply to the FOLDED key: a fixture
    whose whitespace collapsed would test a different number than the one in its own id."""
    victim = _BOUNDARY_SUBMISSION[:victim_len]
    assert len(store._ws_fold(victim)) == victim_len, (
        "the fixture folds to a different length, so this case would not test the length it names")
    assert _BOUNDARY_SUBMISSION.startswith(victim) and len(_BOUNDARY_SUBMISSION) > victim_len
    view = store._LedgerView({store._ws_fold(_BOUNDARY_SUBMISSION): 1}, {}, {})
    assert view.owned_by_ledger(victim) is owned, (
        f"a {victim_len}-character genuine turn against floors of "
        f"contain={store._LEDGER_CONTAIN_MIN_CHARS} / wrap={store._LEDGER_WRAP_MIN_CHARS}: "
        f"expected owned={owned}")


def test_the_floors_the_boundary_walk_was_measured_against_are_unchanged():
    """The walk above is only a re-derivation if the constants are the ones it was measured
    against. A floor changed without the cases changing would leave a green walk describing a
    boundary that had moved — which is exactly what happened to this test once already."""
    assert store._LEDGER_CONTAIN_MIN_CHARS == 50
    assert store._LEDGER_WRAP_MIN_CHARS == 60


def test_containment_does_NOT_claim_a_PREFIX_shaped_row():
    """THE ONE-CLAUSE REPAIR TO `_contained_in_ledger`, AND THE BOUNDARY IT PUTS BACK.

    `any(key in whole)` is true of every PREFIX as well as every interior slice, so a message
    that merely BEGINS a longer submission was absorbed at the containment floor of 50 while the
    wrap rule's own calibrated floor for that exact shape is 60. Measured: victim lengths 58 and
    59 flipped from WRITTEN to SWALLOWED — a safety boundary moving with no test naming the move.

    It is the containment docstring's own argument turned against its implementation. That
    argument prices interior slices as rare BY CONTRAST with prefixes ("history editing produces
    long exact PREFIXES routinely"), and then priced the prefixes at the interior floor anyway.
    So a prefix occurrence no longer counts as containment: prefixes belong to the wrap rule at
    the wrap floor, containment answers for the slices that rule cannot see.

    Both directions, at the same length, so this cannot pass by the rule being disabled:
    a 59-character PREFIX is refused, and the measured 59-character INTERIOR row — the entry's
    own tail from offset 73, a prefix of nothing — is still owned."""
    view = store._LedgerView({store._ws_fold(_SPLICE_FULL): 1}, {}, {})
    prefix59 = _SPLICE_FULL[:59]
    assert len(prefix59) == len(_AUDIT_TAIL_ROW) == 59, "compare like with like, at one length"
    assert prefix59 in _SPLICE_FULL and _AUDIT_TAIL_ROW in _SPLICE_FULL, (
        "premise: both candidates are verbatim substrings, so only their SHAPE differs")
    assert view.owned_by_ledger(prefix59) is False, (
        "a 59-character genuine turn that merely prefixes a longer submission must not be "
        "absorbed by containment — that shape is priced at the wrap floor of 60")
    assert view.owned_by_ledger(_AUDIT_TAIL_ROW) is True, (
        "the measured interior row must still be owned — the repair must narrow containment, "
        "not disable it")


def test_the_wrap_clause_is_LOAD_BEARING_again_and_not_shadowed_by_containment():
    """TWO GUARDS FOR ONE HAZARD MEANS NEITHER IS LOAD-BEARING, so this asserts they are not two.

    While containment claimed prefixes, every row the wrap clause owned was owned by containment
    too (a proper prefix is a substring, and the wrap branch is gated at 60 > 50) — so reverting
    a68fb68's clause changed no result at all and a revert-probe of it proved nothing. With
    prefixes left to the wrap rule the shadow is gone, and that is checkable here rather than
    only in a probe: across the whole range where the wrap clause fires, containment refuses."""
    view = store._LedgerView({store._ws_fold(_BOUNDARY_SUBMISSION): 1}, {}, {})
    for n in range(store._LEDGER_WRAP_MIN_CHARS, len(_BOUNDARY_SUBMISSION)):
        key = store._screen_key(_BOUNDARY_SUBMISSION[:n])
        assert view._contained_in_ledger(key) is False, (
            f"containment still claims the {n}-character prefix — the wrap clause is shadowed "
            "again and neither guard is load-bearing")
        assert view.owned_by_ledger(_BOUNDARY_SUBMISSION[:n]) is True, (
            f"the {n}-character prefix must still be owned, by the WRAP rule")

"""
Phase B (ptyd enhancements) — the snapshot endpoint and the enriched session info.

B1: GET /sessions/{id}/snapshot (utf8 + b64 + 404)
B2: session.info() carries agent_kind + curated env + transcript_path; spawn accepts
    transcript_path; GET /sessions carries the same fields

FIXED, not deleted (train card 2026-08-04_0001, phase 0.1). Two things were wrong with
the previous version and they compounded:

* It was a ``main()`` script with a private ``check()`` helper, so **pytest collected
  zero tests from it**. Every assertion here has been dead in the gate since it was
  written — the 155-test baseline never included one of them.
* It defaulted to ``http://127.0.0.1:8032``, which under the V2 split is **V1**: the
  live protected suite. Run on this box it spawned a bash session on the operator's
  production daemon and deleted it again.

The fix removes the daemon dependency rather than re-pointing it. ptyd's own FastAPI app
runs in-process under ``TestClient`` against a real ``forkpty`` child — the same pattern
as ``agent_observatory/tests/test_chat_ingress_real_ptyd.py`` — so these now run on every
gate, in about a second, and there is no port to point anywhere.
"""
import base64
import os
import sys
import time

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ptyd import daemon  # noqa: E402
from ptyd.session import _infer_agent_kind  # noqa: E402


@pytest.fixture
def client():
    """ptyd's real app over a real pty. Children are killed on the way out."""
    prior = daemon.KILL_CHILDREN_ON_EXIT
    daemon.KILL_CHILDREN_ON_EXIT = True          # never detach a test child
    spawned: list[str] = []
    try:
        with TestClient(daemon.app) as c:
            c.spawned = spawned                  # type: ignore[attr-defined]
            try:
                yield c
            finally:
                for sid in spawned:
                    c.delete(f"/sessions/{sid}", params={"force": 1})
    finally:
        # Leave the module-global singleton as we found it: its shutdown clears neither
        # `_loop` nor `_sessions`, and a later user of `daemon.app` without the lifespan
        # would fork against a CLOSED loop and leave an untrackable child running.
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        daemon.KILL_CHILDREN_ON_EXIT = prior


def _spawn(client, **extra):
    body = {"argv": ["/bin/bash", "--norc", "-i"], "label": "b-test", "cwd": "/tmp"}
    body.update(extra)
    r = client.post("/sessions", json=body)
    assert r.status_code == 201, (r.status_code, r.text)
    info = r.json()
    client.spawned.append(info["id"])
    return info


# --- B2 unit: agent_kind inference (no child, no daemon) --------------------------

def test_agent_kind_inference():
    assert _infer_agent_kind(["claude"]) == "claude"
    assert _infer_agent_kind(["/usr/bin/codex", "x"]) == "codex"
    assert _infer_agent_kind(["/bin/bash", "-i"]) == "shell"


# --- B2: the enriched session info ------------------------------------------------

def test_spawn_echoes_transcript_path_and_curates_env(client):
    info = _spawn(
        client,
        transcript_path="/tmp/fake/transcript.jsonl",
        env={"CLAUDE_CONFIG_DIR": "/tmp/cc", "SECRET_KEY": "must-not-leak"},
    )
    assert info["agent_kind"] == "shell"
    assert info["transcript_path"] == "/tmp/fake/transcript.jsonl"
    assert info.get("env", {}).get("CLAUDE_CONFIG_DIR") == "/tmp/cc"
    assert "SECRET_KEY" not in (info.get("env") or {}), \
        "info() must not echo arbitrary spawn env back over HTTP"


def test_session_list_carries_the_same_fields(client):
    sid = _spawn(client, transcript_path="/tmp/fake/t.jsonl")["id"]
    listed = client.get("/sessions").json()["sessions"]
    mine = next((s for s in listed if s["id"] == sid), None)
    assert mine is not None
    for field in ("agent_kind", "env", "transcript_path"):
        assert field in mine, f"GET /sessions dropped {field}"
    assert mine["transcript_path"] == "/tmp/fake/t.jsonl"


# --- B1: the snapshot endpoint ----------------------------------------------------

def _snapshot_until(client, sid, needle, *, encoding="utf8", timeout=5.0):
    """Poll the real child's output — the reader races the request without this."""
    deadline = time.time() + timeout
    body = ""
    while time.time() < deadline:
        r = client.get(f"/sessions/{sid}/snapshot", params={"encoding": encoding})
        assert r.status_code == 200, (r.status_code, r.text)
        raw = r.json()["bytes"]
        body = base64.b64decode(raw).decode("utf-8", "replace") if encoding == "b64" else raw
        if needle in body:
            return body
        time.sleep(0.1)
    return body


def test_snapshot_utf8_and_b64_agree(client):
    sid = _spawn(client)["id"]
    client.post(f"/sessions/{sid}/input", json={"data": "echo SNAP_B1_OK\n"})
    assert "SNAP_B1_OK" in _snapshot_until(client, sid, "SNAP_B1_OK")
    assert "SNAP_B1_OK" in _snapshot_until(client, sid, "SNAP_B1_OK", encoding="b64")


def test_snapshot_unknown_session_is_404(client):
    assert client.get("/sessions/deadbeefdead/snapshot").status_code == 404


# --- the send gate's bounded read (card send-gate-finish-the-train-s-own-send) ---------------

def test_text_tail_keeps_the_last_rows_of_text_and_the_blanks_inside():
    text = "a\n\nb\nc\n\nd"
    assert daemon._text_tail(text, 2) == "c\n\nd"
    assert daemon._text_tail(text, 3) == "b\nc\n\nd"
    assert daemon._text_tail(text, 9) == text          # fewer rows than asked: all of it


def test_snapshot_tail_rows_answers_only_the_last_rows_of_text(client):
    sid = _spawn(client)["id"]
    client.post(f"/sessions/{sid}/input",
                json={"data": "for i in $(seq 1 30); do echo TAILROW$i; done\n"})
    deadline, whole = time.time() + 5.0, {}
    while time.time() < deadline:
        whole = client.get(f"/sessions/{sid}/snapshot", params={"render": "screen"}).json()
        if "TAILROW30" in whole.get("bytes", ""):
            break
        time.sleep(0.1)
    assert "TAILROW30" in whole["bytes"] and "tail_rows" not in whole
    r = client.get(f"/sessions/{sid}/snapshot", params={"render": "screen", "tail_rows": 5})
    body = r.json()
    assert r.status_code == 200 and body["tail_rows"] == 5
    assert len([ln for ln in body["bytes"].split("\n") if ln.strip()]) == 5
    assert "TAILROW1\n" not in body["bytes"]
    raw = client.get(f"/sessions/{sid}/snapshot", params={"render": "raw", "tail_rows": 5}).json()
    assert "tail_rows" not in raw                       # only a rendered screen is cut


def _guarded_session():
    from ptyd.input_ledger import InputLedger
    from ptyd.session import PtySession
    sess = PtySession.__new__(PtySession)          # the guard reads the ledger only
    sess._input_ledger = InputLedger()
    return sess


def test_the_exact_line_guard_passes_only_the_line_that_was_checked():
    """card send-gate-finish-the-train-s-own-send: an engine finishing its own send presses its
    one Enter only through ``exact`` — the pending line's digest, the submitted-line count, every
    character the machine's, blanks included."""
    import hashlib

    from ptyd.input_ledger import DIRECT
    from ptyd.session import LINE_GUARDS
    assert "exact" in LINE_GUARDS
    sess = _guarded_session()
    sess._input_ledger.assemble(b"Your turn on coding session R1 (auditor). Run x.", None)
    want = {"digest": hashlib.sha256(b"Your turn on coding session R1 (auditor). Run x.")
            .hexdigest(), "line": 0}
    assert sess.pending_digest() == want["digest"]
    assert sess._line_guard_refusal("exact", None, 1, want) is None          # unchanged: go
    assert sess._line_guard_refusal("exact", None, 1, {**want, "line": 1})   # a line went in
    assert sess._line_guard_refusal("exact", None, 1, {"line": 0})           # no digest: no
    assert sess._line_guard_refusal("exact", None, 1, None)
    sess._input_ledger.assemble(b" ", DIRECT)                                # a person's space
    refused = sess._line_guard_refusal("exact", None, 1, want)
    assert refused and refused["refused"] == "pending_line" and refused["written"] == 0
    # ...which the older "own" guard lets through (blank runs carry no source there)
    assert sess._line_guard_refusal("own", None, 1) is None


def test_the_input_record_advertises_the_exact_guard_and_the_line_digest(client):
    import hashlib
    sid = _spawn(client)["id"]
    client.post(f"/sessions/{sid}/input", json={"data": "echo pending"})
    body = client.get(f"/sessions/{sid}/input_log", params={"after": 0}).json()
    assert "exact" in body["line_guards"]
    assert body["pending_digest"] == hashlib.sha256(b"echo pending").hexdigest()
    r = client.post(f"/sessions/{sid}/input", json={
        "data": "\r", "line_guard": "exact", "expect": {"digest": "0" * 64, "line": body["line"]}})
    assert r.json()["refused"] == "pending_line" and r.json()["written"] == 0
    r = client.post(f"/sessions/{sid}/input", json={
        "data": "\r", "line_guard": "exact",
        "expect": {"digest": body["pending_digest"], "line": body["line"]}})
    assert r.json()["written"] == 1 and not r.json().get("refused")


def test_the_exact_guard_is_tied_to_the_output_revision_the_caller_decided_on():
    """A pop-up drawn after the caller's final look is OUTPUT: with ``expect.output_seq`` the
    Enter is refused unless the pane printed nothing since (card send-gate-finish-the-train-s-
    own-send, audit rework #3)."""
    import hashlib
    sess = _guarded_session()
    sess._ring_seq = 41
    sess._input_ledger.assemble(b"go on", None)
    want = {"digest": hashlib.sha256(b"go on").hexdigest(), "line": 0, "output_seq": 41}
    assert sess._line_guard_refusal("exact", None, 1, want) is None
    sess._ring_seq = 42                                  # the pane printed after the look
    refused = sess._line_guard_refusal("exact", None, 1, want)
    assert refused and refused["refused"] == "output_changed" and refused["written"] == 0


def test_the_snapshot_says_which_output_revision_it_shows(client):
    sid = _spawn(client)["id"]
    body = client.get(f"/sessions/{sid}/snapshot", params={"render": "screen"}).json()
    assert isinstance(body["output_seq"], int)
    sess = daemon.manager.get(sid)
    assert body["output_seq"] <= sess.ring_seq()


class _NonBlockingPty:
    """A non-blocking PTY backend whose master accepts nothing (its buffer is full)."""
    blocking_write = False
    asyncio_fd = True

    def __init__(self, accept: int = 0):
        self.accept, self.writes = accept, []

    def write(self, fd, view):
        if not self.accept:
            raise BlockingIOError(11, "would block")
        self.writes.append(bytes(view))
        return len(view)


def _exact_session(pty, line: bytes = b"go on"):
    import asyncio

    from ptyd.input_ledger import InputLedger
    from ptyd.session import PtySession
    sess = PtySession.__new__(PtySession)
    sess.id, sess._pty, sess.master_fd, sess.exit_code = "s1", pty, 99, None
    sess._input_ledger = InputLedger()
    sess._input_lock, sess._write_lock = asyncio.Lock(), asyncio.Lock()
    sess._ring, sess._ring_total, sess._ring_seq, sess._guard = bytearray(), 0, 0, None
    sess._ring_cap = 1 << 20
    sess.cols, sess.rows, sess.last_activity = 40, 6, 0.0
    sess._input_ledger.assemble(line, None)
    return sess


def _expect(sess, line: bytes = b"go on", **extra):
    import hashlib
    return {"digest": hashlib.sha256(line).hexdigest(), "line": sess._input_ledger.line, **extra}


def test_an_exact_write_that_would_block_is_a_verified_zero_byte_refusal():
    """audit rework #4: after the guard accepted, the Enter is ONE immediate attempt — a PTY that
    would block is refused with zero bytes written, never a wait during which output could land."""
    import asyncio
    pty = _NonBlockingPty(accept=0)
    sess = _exact_session(pty)
    res = asyncio.run(sess.deliver_input(b"\r", None, line_guard="exact", expect=_expect(sess)))
    assert res["written"] == 0 and res["refused"] == "would_block" and pty.writes == []
    assert "would block" in res["why"]                       # ptyd says why, in its own words
    assert sess._input_ledger.pending() == "go on"          # nothing submitted


def test_an_exact_write_behind_another_write_is_refused_not_queued():
    import asyncio
    pty = _NonBlockingPty(accept=1)
    sess = _exact_session(pty)

    async def _go():
        await sess._write_lock.acquire()                    # another write is in flight
        try:
            return await sess.deliver_input(b"\r", None, line_guard="exact",
                                            expect=_expect(sess))
        finally:
            sess._write_lock.release()
    res = asyncio.run(_go())
    assert res["written"] == 0 and res["refused"] == "busy" and pty.writes == []
    res = asyncio.run(sess.deliver_input(b"\r", None, line_guard="exact", expect=_expect(sess)))
    assert res["written"] == 1 and pty.writes == [b"\r"]


def _guarded_screen(sess, raw: bytes):
    sess._append_ring(raw)
    text, scr, stream = daemon._render_guard(bytes(sess._ring), sess.cols, sess.rows)
    sess.set_guard_screen(scr, stream, sess.ring_total(), sess.cols, sess.rows,
                          daemon._display_lines, look=text)
    return text


def _spec(sess, text, skip=()):
    import hashlib
    rows = text.splitlines()
    last = max(k for k, r in enumerate(rows) if r.strip())
    return {"total": sess._guard["origin"], "cols": sess.cols, "rows": sess.rows,
            "max_row": last,
            "rows_digest": {str(k): hashlib.sha256(rows[k].rstrip().encode()).hexdigest()
                            for k in range(last + 1) if k not in skip}}


def test_the_guard_screen_follows_the_output_since_the_look_row_by_row():
    """The commit checks the screen brought up to date with ONLY the output since the look: the
    busy row the caller left out may tick; a modal, new content below, a resize are refused."""
    pty = _NonBlockingPty(accept=1)
    sess = _exact_session(pty)
    text = _guarded_screen(sess, b"done.\r\n* Working (1s)\r\n> go on")
    spec = _spec(sess, text, skip={1})
    sess._append_ring(b"\x1b[2;1H* Working (2s)\x1b[3;7H")    # the timer ticks on its own row
    assert sess._line_guard_refusal("exact", None, 1, _expect(sess, screen=spec)) is None
    sess._append_ring(b"\x1b[1;1HDelete it? [y/n]")             # a modal over a decided row
    refused = sess._line_guard_refusal("exact", None, 1, _expect(sess, screen=spec))
    assert refused["refused"] == "screen_changed" and "row 1" in refused["why"]

    sess = _exact_session(_NonBlockingPty(accept=1))
    text = _guarded_screen(sess, b"done.\r\n> go on")
    spec = _spec(sess, text)
    sess._append_ring(b"\r\n\r\n1. Yes  2. No")                   # drawn below the last row
    assert "below" in sess._line_guard_refusal("exact", None, 1,
                                               _expect(sess, screen=spec))["why"]

    sess = _exact_session(_NonBlockingPty(accept=1))
    text = _guarded_screen(sess, b"done.\r\n> go on")
    spec = _spec(sess, text)
    sess.cols = 80                                               # resized after the look
    assert "resized" in sess._line_guard_refusal("exact", None, 1,
                                                 _expect(sess, screen=spec))["why"]


def test_a_guard_snapshot_names_its_guard_screen(client):
    sid = _spawn(client)["id"]
    body = client.get(f"/sessions/{sid}/snapshot", params={"render": "screen", "guard": 1}).json()
    assert set(body["guard"]) == {"total", "cols", "rows"}
    assert daemon.manager.get(sid)._guard["origin"] == body["guard"]["total"]


_WORKING = "* Working (32m 10s \u2022 esc to interrupt)"


def _busy_case(after: str):
    """The guard screen with a busy row on row 2, then ``after`` drawn over that row."""
    sess = _exact_session(_NonBlockingPty(accept=1))
    sess.cols = 60
    text = _guarded_screen(sess, f"done.\r\n{_WORKING}\r\n> go on".encode())
    spec = {**_spec(sess, text, skip={1}), "volatile": [1]}
    sess._append_ring(f"\x1b[2;1H\x1b[2K{after}\x1b[3;7H".encode())
    return sess._line_guard_refusal("exact", None, 1, _expect(sess, screen=spec))


def test_a_left_out_status_row_is_judged_by_ptyds_own_grammar():
    """audit rework #6: a row the caller left out of the digests (``volatile``: row NUMBERS,
    nothing ptyd runs) must still be THE SAME busy row at the commit — only its spinner frame,
    a rotating verb, its time fields and counters may change."""
    from ptyd.session import busy_row, row_skeleton
    assert busy_row(_WORKING) and not busy_row("Apply these changes? [y/n]")
    assert _busy_case("\u25d0 Working (32m 11s \u2022 esc to interrupt)") is None   # ticked
    assert _busy_case("* Working (1h 0m \u2022 esc to interrupt)") is None
    for overlay in ("Apply these changes? [y/n]",
                    "* [y/n] Apply? (32m 11s \u2022 esc to interrupt)",      # the verb replaced
                    "* Workinq (32m 11s \u2022 esc to interrupt)",
                    "* Working (32m 11s \u2022 esc to interrupt) [y/n]",
                    "* Working (32m 11s \u2022 1. Yes 2. No)"):
        refused = _busy_case(overlay)
        assert refused and refused["refused"] == "screen_changed", overlay
        assert "busy status line" in refused["why"], (overlay, refused)
    # claude rotates its verb — ONE capitalised word ending in an ellipsis — and nothing else
    claude = "\u273b Thinking\u2026 (12s \u00b7 \u2193 2.3k tokens \u00b7 esc to interrupt)"
    assert row_skeleton(claude) == row_skeleton(
        "\u273d Pondering\u2026 (13s \u00b7 \u2193 2.4k tokens \u00b7 esc to interrupt)")
    assert row_skeleton(claude) != row_skeleton(
        "\u273d [y/n]\u2026 (13s \u00b7 \u2193 2.4k tokens \u00b7 esc to interrupt)")


def test_a_malformed_or_unsupported_screen_spec_writes_nothing():
    """audit rework #6/#7: nothing a caller sends is compiled or run, and every field is checked
    on its RAW type before anything is converted — anything else is a verified zero-byte
    ``malformed_spec`` refusal, never an exception."""
    sess = _exact_session(_NonBlockingPty(accept=1))
    text = _guarded_screen(sess, b"done.\r\n> go on")
    good = _spec(sess, text)
    no_digests = {k: v for k, v in good.items() if k != "rows_digest"}
    cases = [{"volatile": {"1": "(a+)+$"}}, {"volatile": ["(a+)+$"]}, {"volatile": [True]},
             {"volatile": [-1]}, {"volatile": [sess.rows]}, {"volatile": list(range(17))},
             {"volatile": "1"}, {"volatile": ""}, {"volatile": None}, {"volatile": [1.0]},
             {"rows_digest": {"x": "00"}}, {"rows_digest": ["0"]}, {"rows_digest": []},
             {"rows_digest": ""}, {"rows_digest": None}, {"rows_digest": {"0": "not-hex"}},
             {"rows_digest": {"0": 5}}, {"rows_digest": {str(sess.rows + 3): "0" * 64}},
             {"max_row": "top"}, {"max_row": sess.rows}, {"max_row": -2}, {"max_row": 1.0},
             {"total": "x"}, {"total": None}, {"total": True}, {"total": -1}, {"total": 1.5},
             {"cols": "80"}, {"cols": 0}, {"rows": None}, {"rows": False}]
    for bad in cases:
        refused = sess._line_guard_refusal("exact", None, 1,
                                           _expect(sess, screen={**good, **bad}))
        assert refused and refused["refused"] == "malformed_spec", bad
        assert "malformed" in refused["why"] and refused["written"] == 0, (bad, refused)
    for screen in (no_digests, "x", [], 5, None):
        refused = sess._line_guard_refusal("exact", None, 1, _expect(sess, screen=screen))
        assert refused and refused["refused"] == "malformed_spec", screen
    assert sess._line_guard_refusal("exact", None, 1, _expect(sess, screen=good)) is None
    assert sess._line_guard_refusal("exact", None, 1,
                                    {**_expect(sess, screen=good), "line": True}) is not None
    import asyncio
    for bad in ({"volatile": {"1": "(a+)+$"}}, {"total": "x"}, {"rows_digest": []}):
        res = asyncio.run(sess.deliver_input(b"\r", None, line_guard="exact",
                                             expect=_expect(sess, screen={**good, **bad})))
        assert res["written"] == 0 and res["refused"] == "malformed_spec", (bad, res)
    assert sess._pty.writes == []


def test_digits_outside_the_status_fields_are_literal():
    """audit rework #7: the WHOLE row must parse, and only its genuine moving parts are
    abstracted — a digit in the head (`Working [12]` → `Working [1]`) is literal, and a row with
    a field that is not one of the CLI's own is no busy row, so it may not change at all."""
    from ptyd.session import busy_row, busy_skeleton
    labelled = "* Working [12] (32m 10s • esc to interrupt)"
    assert busy_row(labelled) and "[12]" in busy_skeleton(labelled)

    def case(was: str, now: str):
        sess = _exact_session(_NonBlockingPty(accept=1))
        sess.cols = 60
        text = _guarded_screen(sess, f"done.\r\n{was}\r\n> go on".encode())
        spec = {**_spec(sess, text, skip={1}), "volatile": [1]}
        sess._append_ring(f"\x1b[2;1H\x1b[2K{now}\x1b[3;7H".encode())
        return sess._line_guard_refusal("exact", None, 1, _expect(sess, screen=spec))

    refused = case(labelled, "* Working [1] (32m 11s • esc to interrupt)")
    assert refused and refused["refused"] == "screen_changed", refused
    assert case(labelled, "◑ Working [12] (32m 11s • esc to interrupt)") is None
    odd = "* Working (32m 10s • [12] esc to interrupt)"          # not the CLI's own field
    assert not busy_row(odd)
    refused = case(odd, "* Working (32m 11s • [1] esc to interrupt)")
    assert refused and "changed since the look" in refused["why"], refused
    assert case(odd, odd) is None                                    # unchanged: fine
    for not_busy in ("* Working (32m 10s • esc to interrupt) [y/n]",
                     "* Working (32m 10s • 1. Yes • esc to interrupt)",
                     "* Working (esc to interrupt)", "* Working (32m 10s)",
                     "Working (32m 10s • esc to interrupt)"):
        assert not busy_row(not_busy), not_busy



# OpenCode 1.18.18's busy footer exactly as captured (agent_observatory/tests/fixtures/screens/
# composer/opencode_composer_300rows_after_submit.txt, its row 299)
_OPENCODE_FOOTER = ("   " + "\u2b1d\u2b1d\u2b1d\u2b1d\u2b1d\u25a0\u25a0\u25a0"
                    + "  esc interrupt" + " " * 203 + "tab agents  ctrl+p commands"
                    + " " * 4 + "\u2022 OpenCode 1.18.18")


def test_opencodes_busy_footer_moves_only_its_spinner_bar():
    """audit rework #8: OpenCode's captured busy footer is a busy row by ptyd's own grammar — its
    ONLY moving part is the spinner bar (its length fixed); `esc interrupt` and the rest of the
    footer are literal."""
    from ptyd.session import busy_skeleton
    footer = _OPENCODE_FOOTER
    assert "esc interrupt" in footer and busy_skeleton(footer) is not None
    bar = "⬝⬝⬝⬝⬝■■■"
    assert bar in footer
    for frame in ("■■■⬝⬝⬝⬝⬝",
                  "⬝■■■⬝⬝⬝⬝"):
        assert busy_skeleton(footer.replace(bar, frame)) == busy_skeleton(footer), frame
    for changed in (footer.replace(bar, bar[:-1]),                     # a shorter bar
                    footer.replace(bar, bar[:-1] + "x"),               # not a bar glyph
                    footer.replace("esc interrupt", "esc approve  "),  # the footer's own text
                    footer.replace("ctrl+p commands", "ctrl+p 1. Yes  "),
                    footer.replace("1.18.18", "1.18.19"),              # a digit, literal
                    "   Allow this command? [y/n]"):
        assert busy_skeleton(changed) != busy_skeleton(footer), changed[:60]


def test_opencodes_footer_redraw_passes_the_commit_and_a_modal_does_not():
    """The same, through the guard screen at the commit (ptyd's real pyte, a 300-column pane)."""
    footer = _OPENCODE_FOOTER

    def case(after: str):
        sess = _exact_session(_NonBlockingPty(accept=1))
        sess.cols, sess.rows = 300, 6
        text = _guarded_screen(sess, f"done.\r\n> go on\r\n\r\n{footer}".encode())
        spec = {**_spec(sess, text, skip={3}), "volatile": [3]}
        sess._append_ring(after.encode())
        return sess._line_guard_refusal("exact", None, 1, _expect(sess, screen=spec))
    assert case("\x1b[4;4H■■■⬝⬝⬝⬝⬝") is None
    refused = case("\x1b[4;1H\x1b[2K   Allow this command? [y/n]")
    assert refused["refused"] == "screen_changed" and "row 4" in refused["why"], refused
    refused = case("\x1b[4;14Hesc approve  ")
    assert refused and refused["refused"] == "screen_changed", refused

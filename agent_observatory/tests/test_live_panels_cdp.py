"""The four LIVE SESSIONS panels, read by a real browser off a REAL pane.

WHY THIS FILE EXISTS. These four panels were the only surface in the suite that nothing
automated had ever read. The sole CDP-driving test was ``test_train_history.py``, and it drives
the TRAIN page. Every claim about the Live page rested on a human looking at a screenshot, and a
human looking at a screenshot is not a test: it cannot be re-run, it cannot fail, and the two
cross-checks that made the last screenshot believable (the session id, and a shell-evaluated
marker) were found by the person reading it rather than asserted by anything.

THE FOUR PANELS, and what "rendered correctly" means for each:

  1. TERMINAL   ``#term-screen``          — the selected pane's live screen.
  2. HISTORY    ``#chat-history-panel``   — recent chats: agent badge, preview, relative age,
                                            per-row turn count.
  3. CHANGES    ``#changes``              — read-only git diff of the selected pane's agent cwd.
                                            ABSENT is the correct answer for a pane with no
                                            resolvable repo, so both directions are asserted.
  4. PHOTO      ``#photo-panel``          — click-gated; ABSENT until the operator asks for it.

ABSENCE IS ASSERTED WITH ITS POSITIVE CONTROL BESIDE IT. "The element is hidden" is also what a
panel that can never render looks like, and two of these four are asserted absent — so each is
also driven into its rendering state in the same run: the changes panel by selecting the pane
whose cwd IS a dirty repo, the photo panel by clicking the button that gates it. Without that,
this file would pass just as happily against a page that had lost both panels entirely.

THE PANE IS LIVE, AND THE TEST PROVES IT RATHER THAN ASSUMING IT. The marker sent to the shell is
``echo PANEL_MARKER_$((40+2))`` and the assertion is on ``PANEL_MARKER_42``: the evaluated form
exists only if a real shell evaluated it, so a replayed buffer or a cached render cannot produce
it. That is the same cross-check the supervisor used to believe the screenshot, promoted from an
observation to an assertion.

THE `claude` PANE IS A NAMED SHIM, STATED PLAINLY. One pane is spawned through a symlink called
``claude`` pointing at ``/bin/bash``, so ptyd infers ``agent_kind=claude`` and ``/proc/<pid>/comm``
reads ``claude`` — which is what routes the pane through the archive sweep (history panel) and the
agent-cwd resolution (changes panel). It is a REAL PTY child on a REAL pty; only its NAME is
borrowed. Nothing about the claude product is under test here, and requiring the real CLI plus
credentials would make this file unrunnable in any gate — which is how these panels went
unautomated for the whole campaign. The screen it renders is this suite's own recorded claude
capture, so what the extractors see is a real screen, not a hand-written one.

ISOLATION. Its own ptyd and its own observatory on ephemeral ports, its own recorder tree, and
``HOME`` pointed into ``tmp_path`` — so the photo picker (which clamps to ``$HOME``) browses the
test's directory and never the operator's. The live services on 8131/8132 are not touched, no
pane this file did not create is read, and both children are killed in a finally.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from service_python import service_python

_APP_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _APP_DIR.parent
_SCREENS = _APP_DIR / "tests" / "fixtures" / "screens"
_CLAUDE_CAPTURE = _SCREENS / "claude_session.txt"


# Each child runs on the venv `suitectl install` built for ITS component (changed 2026-11-12):
# ptyd on pty_terminal/.venv, the observatory on agent_observatory/.venv. The old single
# interpreter tried the test runner's python first, so a hand pip-installed uvicorn in the
# system python's user site broke both children (see service_python.py).
_PTYD_PYTHON = service_python(_REPO_ROOT / "pty_terminal")
_OBS_PYTHON = service_python(_APP_DIR)


def _free_port():
    """A port free AND HELD until the caller binds it — same TOCTOU note as
    ``test_train_history._free_port``; the socket is returned so the window stays a scheduling
    delay rather than a service startup."""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    return s.getsockname()[1], s


_CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")

try:
    import websocket as _websocket_client  # noqa: F401
    _HAS_WEBSOCKET_CLIENT = True
except ImportError:
    _HAS_WEBSOCKET_CLIENT = False


def _get(url, timeout=10, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _wait_http(url, what, tries=90, delay=1.0):
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=2).read()
            return
        except Exception:                                       # noqa: BLE001
            time.sleep(delay)
    pytest.fail(f"{what} never came up at {url}")


def _cdp(ws, mid, method, params=None):
    ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
    while True:
        m = json.loads(ws.recv())
        if m.get("id") == mid:
            return m


class _Page:
    """The three CDP calls this file needs, with ids allocated so replies cannot cross."""

    def __init__(self, ws):
        self.ws, self._id = ws, 100

    def evaluate(self, expression):
        self._id += 1
        r = _cdp(self.ws, self._id, "Runtime.evaluate",
                 {"expression": expression, "returnByValue": True, "awaitPromise": True})
        result = r.get("result", {})
        if result.get("exceptionDetails"):
            raise AssertionError(f"page threw: {result['exceptionDetails']}")
        return result.get("result", {}).get("value")

    def json_eval(self, expression):
        raw = self.evaluate(expression)
        return json.loads(raw) if raw else None


#: One expression, run repeatedly, returning EVERY fact this test asserts. Kept as one round trip
#: so the four panels are read from the SAME paint — reading them one at a time would let the
#: 2 s poll repaint between two assertions and report a state the page never actually held.
_SNAPSHOT_JS = """
(function () {
  var q = function (sel) { return document.querySelector(sel); };
  var histRows = [].slice.call(document.querySelectorAll('#ch-list .ch-row')).map(function (r) {
    var t = function (sel) { var e = r.querySelector(sel); return e ? e.textContent : null; };
    return { badge: t('.ch-badge'), when: t('.ch-when'), title: t('.ch-title'), meta: t('.ch-meta') };
  });
  var term = q('#term-screen');
  var changes = q('#changes');
  var photo = q('#photo-panel');
  var hist = q('#chat-history-panel');
  return JSON.stringify({
    panes: [].slice.call(document.querySelectorAll('.term-row')).map(function (r) {
      return { pane: r.dataset.pane, sel: r.classList.contains('sel') }; }),
    terminal: { present: !!term, text: term ? term.textContent : '' },
    history: { present: !!hist, hidden: hist ? hist.hidden : null, rows: histRows },
    changes: { present: !!changes, hidden: changes ? changes.hidden : null,
               body: q('#changes-body') ? q('#changes-body').textContent : '',
               meta: q('#ch-meta') ? q('#ch-meta').textContent : '' },
    photo: { present: !!photo, hidden: photo ? photo.hidden : null,
             text: photo ? photo.textContent : '' }
  });
})()
"""


def _select_pane(page, pane_id):
    got = page.evaluate(
        "(function(){var r=[].slice.call(document.querySelectorAll('.term-row'))"
        f".filter(function(x){{return x.dataset.pane === {json.dumps(pane_id)};}})[0];"
        "if(!r) return 'no-row'; r.click(); return 'clicked';})()")
    assert got == "clicked", f"the pane row for {pane_id} was not on the page ({got})"


def _until(page, predicate, seconds=60):
    """Poll the snapshot until `predicate` holds; return the LAST snapshot either way.

    Returning the last one rather than failing here is deliberate: the caller's assertions then
    report which panel was wrong, instead of a timeout that says only that something was."""
    deadline, snap = time.monotonic() + seconds, None
    while time.monotonic() < deadline:
        snap = page.json_eval(_SNAPSHOT_JS)
        if snap and predicate(snap):
            return snap
        time.sleep(1.0)
    return snap


@pytest.mark.skipif(
    _PTYD_PYTHON is None or _OBS_PYTHON is None or _CHROME is None or not _HAS_WEBSOCKET_CLIENT,
    reason="requires a python that can serve ptyd and the observatory (their installer venvs, "
           "or the test python with requirements.txt) + google-chrome + websocket-client "
           "for a real headless-DOM proof",
)
def test_the_four_live_sessions_panels_render_off_a_live_pane(tmp_path):
    from websocket import create_connection

    home = tmp_path / "home"
    (home / "photos").mkdir(parents=True)
    # A 1x1 PNG: the picker only needs SOMETHING with an image suffix to have a `latest`.
    (home / "photos" / "shot.png").write_bytes(
        bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
                      "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
                      "00000049454e44ae426082"))

    # The dirty repo the CHANGES panel is asserted against, and the plain dir where its absence
    # is the right answer.
    repo = tmp_path / "repo"
    repo.mkdir()
    plain = tmp_path / "plain"
    plain.mkdir()
    env_git = {**os.environ, "HOME": str(home), "GIT_AUTHOR_NAME": "probe",
               "GIT_AUTHOR_EMAIL": "p@p", "GIT_COMMITTER_NAME": "probe",
               "GIT_COMMITTER_EMAIL": "p@p"}
    for args in (["init", "-q", "."], ["add", "f.txt"], ["commit", "-qm", "init"]):
        if args[0] == "add":
            (repo / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
        subprocess.run(["git", *args], cwd=repo, env=env_git, check=True,
                       capture_output=True, timeout=60)
    (repo / "f.txt").write_text("one\nTWO\n", encoding="utf-8")          # the modification the panel must show

    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "claude").symlink_to("/bin/bash")

    ptyd_port, ptyd_hold = _free_port()
    obs_port, obs_hold = _free_port()
    chrome_port, chrome_hold = _free_port()

    env = {**os.environ,
           "HOME": str(home),
           "PTYD_PORT": str(ptyd_port),
           "PTYD_BASE": f"http://127.0.0.1:{ptyd_port}",
           "OBSERVATORY_PORT": str(obs_port),
           "OBSERVATORY_RECORDER_DIR": str(tmp_path / "recorder"),
           "OBSERVATORY_TRAIN_RUNS_DIR": str(tmp_path / "train_runs"),
           # This child boots WITH its lifespan, so the Crew Train autofeed ticks inside it and
           # its first tick runs the startup ORPHAN SWEEP. With only the runs dir isolated, that
           # sweep saw no run lock in tmp, read the LIVE card store, and blocked a genuinely
           # running card as "orphaned by observatory restart" (live, 2026-10-02 run 0001,
           # during a full-suite run). The tick also rewrites train_status.json and can write the
           # calibration-error file — every train file the child touches must be tmp.
           "OBSERVATORY_TRAIN_DIR": str(tmp_path / "train"),
           "OBSERVATORY_TRAIN_STATUS_FILE": str(tmp_path / "train_status.json"),
           "OBSERVATORY_TRAIN_CALIBRATION_FILE": str(tmp_path / "calibration_error.json"),
           "OBSERVATORY_CREW_RUNS_DIR": str(tmp_path / "crew_runs"),
           "OBSERVATORY_CREW_AUTORESUME": "0",
           "OBSERVATORY_CHAT_HISTORY_ARCHIVE_INTERVAL_S": "2"}

    ptyd = obs = chrome = None
    ws = None
    try:
        ptyd_hold.close()
        ptyd = subprocess.Popen([_PTYD_PYTHON, "-m", "ptyd.daemon"],
                                cwd=str(_REPO_ROOT / "pty_terminal"), env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _wait_http(f"http://127.0.0.1:{ptyd_port}/health", "ptyd")

        obs_hold.close()
        obs = subprocess.Popen(
            [_OBS_PYTHON, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(obs_port)],
            cwd=str(_APP_DIR), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _wait_http(f"http://127.0.0.1:{obs_port}/api/health", "observatory")

        # --- the AGENT pane: a real child, named `claude`, sitting in the dirty repo.
        agent = _get(f"http://127.0.0.1:{ptyd_port}/sessions", method="POST", timeout=30,
                     body={"argv": [str(shim / "claude"), "-i"], "cwd": str(repo),
                           "cols": 122, "rows": 43, "label": "claude"})["id"]
        _get(f"http://127.0.0.1:{ptyd_port}/sessions/{agent}/input", method="POST", timeout=30,
             body={"data": f'PS1=""; clear; cat {_CLAUDE_CAPTURE}\n'})

        # --- the SHELL pane: the one the terminal panel is read off, in a non-repo dir.
        shell = _get(f"http://127.0.0.1:{ptyd_port}/sessions", method="POST", timeout=30,
                     body={"argv": ["/bin/bash", "-i"], "cwd": str(plain),
                           "cols": 122, "rows": 43, "label": "bash"})["id"]
        _get(f"http://127.0.0.1:{ptyd_port}/sessions/{shell}/input", method="POST", timeout=30,
             body={"data": 'PS1=""; clear; echo PANEL_MARKER_$((40+2))\n'})

        # The history panel renders what the archive sweep has written, so wait for the WRITE
        # rather than for a duration — the sweep is on its own clock and a fixed sleep here is
        # the "wait that accepts the pre-state" the train test was repaired from.
        for _ in range(90):
            chats = _get(f"http://127.0.0.1:{obs_port}/api/chat_history?limit=5", timeout=20)
            if chats.get("chats"):
                break
            time.sleep(1)
        else:
            pytest.fail("the archive sweep never wrote a chat — the history panel would be empty "
                        "for a reason that is not the page's fault")

        chrome_hold.close()
        chrome = subprocess.Popen(
            [_CHROME, "--headless=new", "--disable-gpu", "--no-sandbox", "--remote-allow-origins=*",
             f"--remote-debugging-port={chrome_port}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        for _ in range(60):
            try:
                for t in json.load(urllib.request.urlopen(
                        f"http://127.0.0.1:{chrome_port}/json", timeout=2)):
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = t["webSocketDebuggerUrl"]
                        break
                if ws_url:
                    break
            except Exception:                                   # noqa: BLE001
                pass
            time.sleep(0.3)
        assert ws_url, "could not reach Chrome CDP"

        ws = create_connection(ws_url, max_size=None)
        page = _Page(ws)
        _cdp(ws, 1, "Page.enable")
        _cdp(ws, 2, "Runtime.enable")
        _cdp(ws, 3, "Page.navigate", {"url": f"http://127.0.0.1:{obs_port}/"})

        snap = _until(page, lambda s: len(s["panes"]) >= 2 and s["history"]["rows"], seconds=90)
        assert snap, "the live page never rendered anything at all"
        assert len(snap["panes"]) >= 2, f"both panes must be listed: {snap['panes']}"

        # ---------------------------------------------------------------- 2. HISTORY panel
        hist = snap["history"]
        assert hist["present"], "#chat-history-panel is not in the DOM at all"
        assert hist["hidden"] is False, "the History panel never became visible"
        assert hist["rows"], "the History panel rendered no rows"
        row = hist["rows"][0]
        assert row["badge"] == "claude", f"the agent badge is wrong: {row}"
        assert row["when"] and ("ago" in row["when"] or "now" in row["when"]), (
            f"the row carries no relative age: {row}")
        assert row["title"] and row["title"] != "(no messages)", (
            f"the row carries no preview: {row}")
        assert row["meta"] and "turn" in row["meta"], f"the row carries no turn count: {row}"

        # ---------------------------------------------------------------- 1. TERMINAL panel
        _select_pane(page, shell)
        snap = _until(page, lambda s: "PANEL_MARKER_42" in s["terminal"]["text"], seconds=60)
        assert snap["terminal"]["present"], "#term-screen is not in the DOM"
        assert "PANEL_MARKER_42" in snap["terminal"]["text"], (
            "the terminal panel never showed the shell's OUTPUT. The marker was sent as "
            "PANEL_MARKER_$((40+2)): the evaluated form can only come from a live shell, so its "
            "absence means the panel is not rendering a live pane.\n"
            f"  tail seen: {snap['terminal']['text'][-300:]!r}")

        # ------------------------------------------- 3. CHANGES panel: ABSENT is correct here
        assert snap["changes"]["present"], "#changes is not in the DOM — absence cannot be read"
        assert snap["changes"]["hidden"] is True, (
            "the changes panel rendered for a pane whose cwd is not a repo: "
            f"{snap['changes']['meta']!r}")
        assert snap["photo"]["present"], "#photo-panel is not in the DOM"
        assert snap["photo"]["hidden"] is True, "the photo panel showed without being asked for"

        # ------------------------------- 3b. and the POSITIVE CONTROL that makes absence mean it
        _select_pane(page, agent)
        snap = _until(page, lambda s: s["changes"]["hidden"] is False, seconds=60)
        assert snap["changes"]["hidden"] is False, (
            "the changes panel stayed hidden for a pane whose cwd IS a dirty git repo — so the "
            "absence asserted above proves nothing")
        assert "f.txt" in snap["changes"]["body"], (
            f"the changes panel is open but shows no diff: {snap['changes']['body'][:200]!r}")
        assert "+TWO" in snap["changes"]["body"].replace("\n", ""), (
            f"the diff does not carry the modification: {snap['changes']['body'][:300]!r}")
        assert "HEAD" in snap["changes"]["meta"], f"no HEAD in the meta line: {snap['changes']['meta']!r}"

        # ---------------------------------------------------- 4. PHOTO panel: click-gated, opens
        page.evaluate("document.getElementById('btn-photo').click()")
        snap = _until(page, lambda s: s["photo"]["hidden"] is False, seconds=30)
        assert snap["photo"]["hidden"] is False, (
            "the photo panel never opened when its button was clicked — so 'hidden' above was "
            "not a click-gate, it was a panel that does not render")
        assert str(home) in snap["photo"]["text"], (
            f"the picker did not render the browsed folder: {snap['photo']['text'][:200]!r}")
        assert "photos" in snap["photo"]["text"], (
            f"the picker listed no folders: {snap['photo']['text'][:200]!r}")

        # ----------------------------------- 5. ROLLOVER: the chain, on the panel that shows it
        #
        # Item 10's live acceptance, promoted from a screenshot to an assertion for exactly the
        # reason at the top of this file: a human looking at a screenshot cannot be re-run and
        # cannot fail. A chat that crosses the 8 MiB append cap ROLLS to a new segment, and the
        # History panel is the surface the operator reads to find out where a conversation went.
        # If the roll is invisible here, the earlier half looks like an unrelated chat and the
        # newer half looks like a talk that began mid-sentence.
        #
        # THE CAP IS THE REAL ONE — 8 MiB, not a lowered probe value. The observatory is a
        # separate process here, so there is nothing to monkeypatch, and that is a feature: this
        # drives the same constant production runs on. The chat is grown to it by appending ONE
        # well-formed assistant section (a turn, not padding, so the file still parses as a
        # transcript), and the turn that crosses it is sent through the send box — the same route
        # the operator's composer uses. That route writes synchronously, but it does not decide who
        # rolls: the archive sweep re-offers the pane's replies on its own clock, and whichever
        # write first finds the file at the cap rolls it. The sweep won 13 of 16 measured runs, so
        # those replies can reach the new segment before this turn does. (They are stored again
        # only because this padding, written past the pane, pushes them out of the roll's dedup
        # carry. A chat grown through the pane does not: test_chat_rollover's
        # test_DEDUP_the_boundary_does_not_RE_EMIT_what_the_old_segment_holds.)
        # Read the store root the OBSERVATORY resolved, not one re-derived here. The suite's
        # store guard exports OBSERVATORY_CHAT_HISTORY_DIR per test and the subprocess inherits
        # it, so it wins over the RECORDER_DIR sibling — deriving the path a second time is how a
        # probe ends up writing somewhere the product is not reading.
        chat_dir = Path(env.get("OBSERVATORY_CHAT_HISTORY_DIR",
                                str(tmp_path / "recorder" / "chat_history")))
        agent_chat = _get(f"http://127.0.0.1:{obs_port}/api/chat_history?limit=20",
                          timeout=20)["chats"][0]["chat_id"]
        chat_file = next(f for f in chat_dir.glob(f"*{agent_chat}.md"))
        with chat_file.open("a", encoding="utf-8") as fh:
            fh.write("## 2026-08-12 15:00:00 Europe/Athens - assistant\n\n"
                     + ("a very long reply from before the roll " * 32) * 6800 + "\n\n")
        assert chat_file.stat().st_size >= 8 * 1024 * 1024, chat_file.stat().st_size

        _get(f"http://127.0.0.1:{obs_port}/api/pane/{agent}/send", method="POST", timeout=30,
             body={"text": "the turn that crosses the cap", "enter": True})

        # WAIT ON THE STORE FIRST, THEN ON THE PANEL — two waits, because there are two things
        # that can be late and only one of them is a browser problem. The roll writes the OLD
        # segment's backlink BEFORE minting the new segment (store.py: that order is what makes a
        # roll idempotent across a crash), so between those two steps the store legitimately holds
        # a closed segment naming a successor that is not listed yet. A single DOM wait spends its
        # whole budget inside that window and then reports it as "the panel did not render" —
        # which is how this test spent its life flaking under load while blaming Chrome.
        rolled = None
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            chats = _get(f"http://127.0.0.1:{obs_port}/api/chat_history?limit=20",
                         timeout=20)["chats"]
            rolled = next((c for c in chats if c.get("rolled_from")), None)
            if rolled:
                break
            time.sleep(1.0)
        assert rolled, (
            "the STORE never listed the rolled segment: no chat carries `rolled_from` within 60s. "
            + ("the closed segment already names a successor, so the roll wrote its backlink and "
               "then failed to mint the new segment — a half-roll, not a slow panel. "
               if any(c.get("rolled_to") for c in chats) else
               "and no chat carries `rolled_to` either, so the roll never began — the turn that "
               "crosses the cap did not land. ")
            + f"chats: {[(c.get('chat_id'), c.get('rolled_from'), c.get('rolled_to')) for c in chats]}")

        # Only now is the panel's turn, and its budget is sized off the page's OWN cadence rather
        # than a round number. `refreshHistory` is driven by `adaptiveTimer(... document.hidden ?
        # HIDDEN_MS : 5000)` in static/app.js, and HIDDEN_MS is 30s — a headless page reports
        # itself hidden, so the History panel here re-fetches every 30 SECONDS, not every 5. The
        # original 60s budget was therefore one-and-a-bit heartbeats, and whether it caught the
        # second one was a coin toss: that, not the browser being slow, is what made this test
        # flake. Four heartbeats of margin. Costs nothing when it passes — `_until` returns the
        # moment the predicate holds, so the happy path stays ~17s.
        #
        # No fireNow() lever exists from out here: the visibilitychange handler only forces a
        # round when the page becomes VISIBLE, and nothing refresh-related is exposed on
        # `window.Observatory`. Adding a hook to production JS to make a test faster would be
        # paying for the test with the product.
        #
        # THE ROW IS FINAL ONLY ONCE IT CARRIES THE SENT TURN. Until that turn lands the segment has
        # no user turn, so `_preview_of` correctly titles it with its first reply. Stopping at the
        # first sign of the chain line let a refresh from inside that gap fail the test; the row
        # corrected itself on the next refresh every time (2s, 3 of 3 measured).
        snap = _until(page, lambda s: any((r["title"] or "") == "the turn that crosses the cap"
                                          and "continues an earlier segment" in (r["meta"] or "")
                                          for r in s["history"]["rows"]), seconds=125)
        rows = {(r["title"] or ""): (r["meta"] or "") for r in snap["history"]["rows"]}
        # Read off the raw rows: `rows` is keyed by title, and two segments can share one.
        if not any("continues an earlier segment" in (r["meta"] or "") for r in snap["history"]["rows"]):
            vis = page.json_eval("JSON.stringify({hidden: document.hidden, state: document.visibilityState})")
            raise AssertionError(
                "the new segment's row does not say it continues one — the operator has no way to "
                "see that the conversation did not start there. The API DOES report the segment "
                f"({rolled.get('chat_id')} rolled_from={rolled.get('rolled_from')}), so this is "
                f"the panel failing to render what the store already has. page visibility: {vis} "
                f"(hidden ⇒ a {30}s refresh heartbeat). rows: {rows} raw: {snap['history']['rows']}")
        assert any("continued in a later segment" in m for m in rows.values()), (
            f"and the closed segment does not say where it went. rows: {rows}")
        assert "the turn that crosses the cap" in rows, (
            f"the turn that crossed the cap is not previewed on any row: {list(rows)}")
        # The closed segment is oversized, so its turn count comes from a bounded HEAD read and
        # is a FLOOR. The row must say so rather than print a number that is simply wrong.
        closed = next(m for t, m in rows.items() if "continued in a later segment" in m)
        assert "+ turns" in closed, (
            f"the truncated row states its head-read count as if it were exact: {closed!r}")
    finally:
        for hold in (ptyd_hold, obs_hold, chrome_hold):
            try:
                hold.close()
            except OSError:
                pass
        if ws is not None:
            try:
                ws.close()
            except Exception:                                   # noqa: BLE001
                pass
        for proc in (chrome, obs, ptyd):
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)

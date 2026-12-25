"""THE POP-UP GUARD — no automated keystroke into a CLI pop-up the suite does not recognise.

The incident (train run 2026-11-12_0001, claude 2.1.322, macOS 14): the boot gate answered claude's
trust menu, then claude drew a NEW modal — "Try the new fullscreen renderer?" (❯ 1. Yes, try it /
2. Not now). Nothing knew it; ``wait_ready`` timed out and proceeded anyway; the first setup line
(``/model opus`` + Enter) went INTO the modal; its Enter picked "Yes, try it" and claude wrote
``"tui": "fullscreen"`` into the operator's global ``~/.claude/settings.json``.

``fixtures/popups/claude_2.1.322_trust_then_upsell.ansi`` is the REAL pty byte stream of that pane
(ptyd snapshot of the coder pane) — trust menu → upsell → the screen after "Yes" was picked — with
the home-folder path replaced by ``/home/user/project`` and nothing else changed. Its frames are
rendered here with the same pyte recipe ptyd's ``render=screen`` uses.

What is pinned:

* the catalogue reads every real frame right, and every picker fixture the suite navigates is
  KNOWN (never "unknown" — the funnel would refuse the navigators' keys);
* the boot gate + setup over the REAL send funnel (``observatory.actions``), against a pane that
  replays the real frames: "Not now" is selected BY TEXT and no setup text reaches the upsell —
  with the cursor starting on "Yes" and with it already on "Not now";
* an unknown numbered menu with claude's footer: not one byte is sent, the boot gate refuses;
* the funnel's policy: automated input never answers a pop-up it does not know, a person's input
  is never refused;
* the departure refuses (the card stays on the rails) and a mid-run send HOLDS the run;
* the settings-drift alarm names the key, hides secret values, and never writes a file.
"""
from __future__ import annotations

import json
import os
import pathlib

import pytest

from common import popups

#: Written for the guard's STRICT mode (every unknown screen refuses and holds); the default
#: owner rule of 2026-12-15 is tested in test_popup_guard_owner_rule.py.
pytestmark = pytest.mark.usefixtures("strict_unknown")

_FIX = pathlib.Path(__file__).resolve().parent / "fixtures"
RAW = (_FIX / "popups" / "claude_2.1.322_trust_then_upsell.ansi").read_bytes()
_COLS, _ROWS = 120, 50                # the incident pane's width (its rules are 119 cells wide)


def _render(raw: bytes) -> str:
    """ptyd's ``render=screen`` recipe (pty_terminal/ptyd/daemon.py ``_render_screen``)."""
    import pyte
    screen = pyte.Screen(_COLS, _ROWS)
    pyte.ByteStream(screen).feed(raw)
    return "\n".join(line.rstrip() for line in screen.display).rstrip("\n")


def _cut(after: bytes, start: int = 0) -> int:
    return RAW.index(after, start) + len(after)


# The real frames, cut where each screen is fully drawn.
_I_TRUST = _cut("Esc\x1b[25Gto\x1b[28Gcancel".encode())
_I_TRUST_MOVED = _cut("Yes, I trust this folder\x1b[39m".encode(), _I_TRUST)
_I_UPSELL = _cut("Esc\x1b[26Gto\x1b[29Gcancel".encode(), _I_TRUST_MOVED)
TRUST = _render(RAW[:_I_TRUST])                     # ❯ No, exit / Yes, I trust this folder
TRUST_MOVED = _render(RAW[:_I_TRUST_MOVED])         # cursor moved onto "Yes, I trust this folder"
UPSELL = _render(RAW[:_I_UPSELL])                   # ❯ 1. Yes, try it / 2. Not now
AFTER_YES = _render(RAW)                            # fullscreen renderer ON — what the incident did
UPSELL_ON_NOT_NOW = (UPSELL.replace("❯ 1. Yes, try it", "  1. Yes, try it")
                     .replace("    2. Not now", "  ❯ 2. Not now"))
#: An idle claude after "Not now": the banner, then the composer box and its status line.
IDLE = "\n".join(UPSELL.splitlines()[:5] + [
    "", "─" * 119, "❯ ", "─" * 119, "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ? for shortcuts"])

#: The audit's reproduction (rework #1): a numbered menu with NO cursor and NO footer.
BARE_LIST = "\n".join(UPSELL.splitlines()[:5] + [
    "", "  New storage preference?", "", "  1. Enable cloud sync", "  2. Keep local"])
#: The audit's qwen reproduction: an upsell that shares qwen's PICKER footer.
QWEN_UPSELL = ("  Enable automatic account upgrades?\n\n  › 1. Enable billing\n"
               "    2. Keep current plan\n\n  Enter to select, ↑↓ to navigate, Esc to close")
#: A pop-up NO catalogue entry describes, in claude's own shape and footer.
UNKNOWN = "\n".join(UPSELL.splitlines()[:5] + [
    "", "─" * 119, "  Turn on the experimental memory sync?", "",
    "  ❯ 1. Yes, sync it", "    2. Not this time", "", "  Enter to confirm · Esc to cancel"])


# ===================================================================== the catalogue (data)
class TestCatalogue:
    def test_every_entry_is_complete_data(self):
        ids = [p.id for p in popups.CATALOGUE]
        assert len(ids) == len(set(ids)), "catalogue ids must be unique"
        for p in popups.CATALOGUE:
            assert p.kind in popups.KINDS, p.id
            assert p.match and all(m.strip() for m in p.match), p.id
            assert p.first_seen and p.evidence, f"{p.id}: first-seen version + evidence are required"
            if p.kind == popups.DISMISS:
                assert p.answer == "" and p.options, (
                    f"{p.id}: a dismiss entry is answered by Esc, never a row; its options "
                    f"name the rows that anchor its block")
            elif p.kind != popups.PICKER:
                assert any(popups._label_is(p.answer, o) for o in p.options), (
                    f"{p.id}: the answer must be one of its own rows, by text")

    def test_every_entry_names_runtimes_the_suite_spawns(self):
        cfg = json.loads((pathlib.Path(__file__).resolve().parents[1] / "train"
                          / "agent_config.json").read_text(encoding="utf-8"))
        agents = set((cfg.get("agents") or {}).keys())
        for p in popups.CATALOGUE:
            assert set(p.runtimes) <= agents, f"{p.id}: {set(p.runtimes) - agents} not in agent_config"

    def test_the_trust_wordings_have_ONE_home(self):
        """panes, calibration and the pre-flight read the catalogue's lists — no copies left."""
        from conveyor_engine import panes, preflight
        from conveyor_engine.calibration import probes
        assert panes._TRUST_MARKERS is popups.TRUST_MARKERS
        assert panes._TRUST_DECLINE is popups.TRUST_DECLINE
        assert probes._TRUST_PROMPT_MARKERS is popups.TRUST_MARKERS
        assert preflight._CODEX_UPDATE_ENTRY is popups.entry("codex-update-menu")

    def test_the_trust_markers_still_cover_every_wording_they_used_to(self):
        for old in ("trust the contents", "trust this folder", "yes, i trust", "yes, continue",
                    "yes, i accept", "do you trust the contents"):
            assert any(old in m or m in old for m in popups.TRUST_MARKERS), old


# ===================================================================== reading the real frames
class TestRealFrames:
    def test_the_2_1_322_trust_menu_is_known_with_the_cursor_on_the_decline(self):
        v = popups.detect(TRUST, "claude")
        assert (v.state, v.id) == ("known", "claude-trust-folder")
        assert v.rows == ["no, exit", "yes, i trust this folder"]
        assert (v.cursor, v.target) == (0, 1)

    def test_the_moved_cursor_is_seen_on_the_affirmative(self):
        v = popups.detect(TRUST_MOVED, "claude")
        assert (v.id, v.cursor, v.target) == ("claude-trust-folder", 1, 1)

    def test_the_worktree_trust_menu_says_repository_and_is_known(self):
        """Run 2026-12-23_0003: in a git worktree claude asks about the REPOSITORY. The folder entry
        missed it, the setup line's Enter hit 'No, exit' and the pane was gone."""
        from conveyor_engine import preflight
        raw = (_FIX / "popups" / "claude_2.1.358_trust_repository.ansi").read_bytes()
        screen = _render(raw)
        v = popups.detect(screen, "claude")
        assert (v.state, v.id) == ("known", "claude-trust-repository")
        assert v.rows == ["no, exit", "yes, i trust this repository"]
        assert (v.cursor, v.target) == (0, 1)
        assert preflight.trust_menu(screen)
        moved = (screen.replace("❯ No, exit", "  No, exit")
                 .replace("  Yes, I trust this repository", "❯ Yes, I trust this repository"))
        v = popups.detect(moved, "claude")
        assert (v.id, v.cursor, v.target) == ("claude-trust-repository", 1, 1)

    def test_the_upsell_is_known_and_its_answer_is_NOT_NOW_by_text(self):
        v = popups.detect(UPSELL, "claude")
        assert (v.state, v.id, v.entry.kind) == ("known", "claude-fullscreen-renderer-upsell",
                                                 popups.DECLINE_UPSELL)
        assert v.rows == ["yes, try it", "not now"]
        assert (v.cursor, v.target) == (0, 1)
        assert "Try the new fullscreen renderer?" in v.excerpt

    def test_the_screen_after_yes_shows_no_popup(self):
        assert popups.detect(AFTER_YES, "claude").state == "none"
        assert popups.detect(IDLE, "claude").state == "none"

    def test_the_upsell_reads_ASKING_and_the_unnumbered_trust_menu_does_not(self):
        """What PaneState sees (the briefing asked): the upsell's ``❯ 1.`` row trips the ASKING
        heuristic, so IDLE never came and wait_ready ran out its 45 s; the 2.1.322 trust menu has no
        numbers and reads as plain idle — which is why trust is confirmed BEFORE the IDLE wait."""
        from observatory import holo_terminal
        assert holo_terminal._ASKING_RE.search(UPSELL)
        assert not holo_terminal._ASKING_RE.search(TRUST)

    def test_an_unknown_menu_with_claudes_footer_is_UNKNOWN(self):
        v = popups.detect(UNKNOWN, "claude")
        assert v.state == "unknown" and v.entry is None
        assert "Turn on the experimental memory sync?" in v.excerpt

    @pytest.mark.parametrize("footer", [
        "Enter to confirm · Esc to cancel", "Press enter to continue",
        "Press enter to confirm or esc to go back", "↑↓ navigate · Enter select · Esc cancel",
        "Enter to select · ↑/↓ to navigate · Esc to cancel"])
    def test_any_chooser_footer_at_the_bottom_is_a_popup(self, footer):
        screen = "  Something new?\n\n  › Do it\n    Do not\n\n  " + footer
        assert popups.detect(screen, "codex").state == "unknown"


class TestNoFalseAlarms:
    def test_menu_text_in_a_transcript_above_an_idle_composer_is_not_a_popup(self):
        """An agent that prints a menu (this very card's coder reads the incident screen) must not
        make the pane look like it is waiting: the composer is drawn BELOW it."""
        transcript = UPSELL.splitlines()[5:] + UNKNOWN.splitlines()[5:]
        screen = "\n".join(UPSELL.splitlines()[:5] + transcript + IDLE.splitlines()[5:])
        assert popups.detect(screen, "claude").state == "none"

    def test_prose_mentioning_the_footer_is_not_a_footer(self):
        screen = ("⏺ The modal's footer says Enter to confirm · Esc to cancel, so I…\n"
                  "─" * 40 + "\n❯ \n" + "─" * 40 + "\n  ? for shortcuts")
        assert popups.detect(screen, "claude").state == "none"

    def test_a_picker_phrase_wrapped_over_two_lines_still_reads(self):
        screen = (" Select model\n Switch between Claude\n models. Your pick…\n ❯ 1. Opus\n   2. Sonnet\n"
                  " Enter to set as default · s to use this session only · Esc to cancel")
        assert popups.detect(screen, "claude").id == "claude-model-picker"

    def test_a_busy_line_is_not_a_chooser(self):
        assert popups.detect("✻ Thinking… (esc to interrupt)", "claude").state == "none"

    #: The fixture screens that show NO menu (an idle prompt, a finished update) — everything else
    #: under fixtures/calibration is a real menu the suite drives (audit rework #2: this test used
    #: to accept "none" for a real menu, which hid the Hermes / Grok / OpenCode pickers).
    _NOT_MENUS = {"kimi_none.txt", "codex_clean_prompt_screen.txt", "codex_update_success_screen.txt"}

    @pytest.mark.parametrize("path", sorted((_FIX / "calibration").glob("*.txt"))
                             + sorted((_FIX / "preflight").glob("*_screen.txt")),
                             ids=lambda p: p.name)
    def test_every_real_menu_fixture_is_KNOWN_and_every_other_screen_is_none(self, path):
        """A menu the navigators / calibration probes drive is in the catalogue (KNOWN — its keys
        are allowed, arbitrary text is refused); a screen with no menu reads as no pop-up."""
        screen = path.read_text(encoding="utf-8", errors="replace")
        v = popups.detect(screen, path.name.split("_")[0])
        want = "none" if path.name in self._NOT_MENUS else "known"
        assert v.state == want, (v.state, v.id, v.excerpt)

    def test_the_pickers_the_navigators_open_are_known_pickers(self):
        for name, rt, pid in (("codex_model.txt", "codex", "codex-model-picker"),
                              ("codex_effort.txt", "codex", "codex-reasoning-picker"),
                              ("antigravity_model.txt", "antigravity", "antigravity-model-picker"),
                              ("kimi_model.txt", "kimi", "kimi-model-picker"),
                              ("claude_model.txt", "claude", "claude-model-picker")):
            v = popups.detect((_FIX / "calibration" / name).read_text(encoding="utf-8"), rt)
            assert (v.state, v.id) == ("known", pid), name


# ============================================================ the funnel's policy (pure)
class TestFunnelPolicy:
    def test_unknown_refuses_everything(self):
        v = popups.detect(UNKNOWN, "claude")
        for kw in ({"text": "/model opus"}, {"keys": ("Enter",)}, {"keys": ("Escape",)},
                   {"keys": ("Down",)}, {"text": "2"}):
            assert popups.automated_send_refusal(v, **kw).startswith("refused"), kw

    def test_known_popup_no_text_and_enter_only_on_the_answer(self):
        v = popups.detect(UPSELL, "claude")
        assert popups.automated_send_refusal(v, text="/model opus")
        assert popups.automated_send_refusal(v, keys=("Enter",)), "Enter would pick 'Yes, try it'"
        assert popups.automated_send_refusal(v, keys=("Down", "Enter")) == ""
        assert popups.automated_send_refusal(v, keys=("Down",)) == ""
        assert popups.automated_send_refusal(v, keys=("Escape",))
        assert popups.automated_send_refusal(v, keys=("C-u",))

    def test_the_update_menu_only_when_the_preflight_declares_it(self):
        v = popups.detect((_FIX / "preflight" / "codex_update_menu_screen.txt")
                          .read_text(encoding="utf-8"), "codex")
        assert v.id == "codex-update-menu"
        assert popups.automated_send_refusal(v, keys=("Enter",))
        assert popups.automated_send_refusal(v, keys=("Enter",), answering="codex-update-menu") == ""

    def test_no_popup_allows_everything(self):
        assert popups.automated_send_refusal(popups.detect(IDLE, "claude"), text="/model opus") == ""


# ================================================ the answerer over a pane replaying real frames
class _Pane:
    """A claude pane replaying the REAL 2.1.322 frames, driven by the bytes ptyd would receive.

    Keys move the cursor the way claude does; Enter picks the row under the cursor; text in a
    pop-up is recorded as ``typed_into_popup`` (the defect). After "Not now" the pane is IDLE and
    takes setup lines into its composer."""

    def __init__(self, start: str, after_not_now: str = "IDLE"):
        self.frame = start
        self.after_not_now = after_not_now
        self.picked: list = []
        self.typed_into_popup: list = []
        self.bytes: list = []
        self.composer = ""
        self.submitted: list = []
        self.quit = False

    @property
    def screen(self) -> str:
        if self.frame == "IDLE":
            body = IDLE.splitlines()
            idx = body.index("❯ ")
            body[idx] = "❯ " + self.composer
            return "\n".join(body[:5] + [f"> {s}" for s in self.submitted] + body[5:])
        return {"TRUST": TRUST, "TRUST_MOVED": TRUST_MOVED, "UPSELL": UPSELL,
                "UPSELL_NOT_NOW": UPSELL_ON_NOT_NOW, "AFTER_YES": AFTER_YES,
                "UNKNOWN": UNKNOWN, "BARE_LIST": BARE_LIST}[self.frame]

    def write(self, data: bytes) -> None:
        self.bytes.append(data)
        f = self.frame
        if f in ("TRUST", "TRUST_MOVED", "UPSELL", "UPSELL_NOT_NOW", "UNKNOWN", "BARE_LIST"):
            if data == b"\x1b[B":
                self.frame = {"TRUST": "TRUST_MOVED", "UPSELL": "UPSELL_NOT_NOW"}.get(f, f)
            elif data == b"\x1b[A":
                self.frame = {"TRUST_MOVED": "TRUST", "UPSELL_NOT_NOW": "UPSELL"}.get(f, f)
            elif data == b"\r":
                if f == "TRUST":
                    self.quit = True                     # "No, exit"
                elif f == "TRUST_MOVED":
                    self.frame = "UPSELL"
                elif f == "UPSELL":
                    self.picked.append("Yes, try it")    # THE INCIDENT
                    self.frame = "AFTER_YES"
                elif f == "UPSELL_NOT_NOW":
                    self.picked.append("Not now")
                    self.frame = self.after_not_now
                else:
                    self.picked.append("unknown:row1")
            else:
                self.typed_into_popup.append(data)
            return
        if data == b"\x15":
            self.composer = ""
        elif data == b"\r":
            if self.composer:
                self.submitted.append(self.composer)
            self.composer = ""
        elif not data.startswith(b"\x1b"):
            self.composer += data.decode("utf-8", "replace")


@pytest.fixture
def live_pane(monkeypatch):
    """The REAL LiveTransport + the REAL actions send funnel, over a scripted claude pane."""
    from conveyor_engine import panes
    from observatory import actions, holo_terminal

    made = {}

    def _install(start: str, *, popup_state: str = "IDLE", after_not_now: str = "IDLE"):
        pane = _Pane(start, after_not_now)
        sid = "fake-claude"
        monkeypatch.setattr(holo_terminal, "capture",
                            lambda _sid, lines=None, scrollback=None: (
                                "\n".join(pane.screen.splitlines()[-lines:]) if lines else pane.screen))
        monkeypatch.setattr(holo_terminal, "capture_checked",
                            lambda _sid, lines=None: (
                                "\n".join(pane.screen.splitlines()[-lines:]) if lines else pane.screen))
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": sid, "command": "claude", "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(actions.ptyd_client, "input",
                            lambda _sid, data, **_kw: pane.write(data) or {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)

        class _PS:                       # PaneState: a pop-up frame reads `popup_state`
            def update(self, _sid, _t):
                return popup_state if popups.detect(pane.screen, "claude").showing else "IDLE"

            def state_since(self, _sid):
                return 0.0
        monkeypatch.setattr(holo_terminal, "PaneState", _PS)
        made["pane"], made["sid"] = pane, sid
        return pane, panes.PaneHandle(role="CO", runtime="claude", session_id=sid, cwd="/w")

    return _install


_CFG = {"agents": {"claude": {"setup_template": ["/model {model}", "/effort {effort}"]}}}
_CARD = {"slug": "pop", "loadout": {"CO": {"agent": "claude", "model": "opus", "effort": "high"}}}


def _depart_co(handle):
    from conveyor_engine import panes
    return panes.spawn_and_brief_role("CO", _CARD, {"run_id": "r", "workspace": "/w"},
                                      panes.LiveTransport(), cfg=_CFG, handle=handle,
                                      briefing_for=lambda *_a: "BRIEFING")


class TestBootGateOverTheRealFrames:
    @pytest.mark.parametrize("popup_state", ["IDLE", "ASKING"])
    def test_trust_then_upsell_NOT_NOW_by_text_and_no_setup_text_in_the_upsell(self, live_pane,
                                                                                popup_state):
        """THE INCIDENT, replayed: before the fix the upsell got ``/model opus`` and its Enter
        picked "Yes, try it". Both PaneState readings of a static modal are covered."""
        pane, handle = live_pane("TRUST", popup_state=popup_state)
        assert _depart_co(handle) is handle
        assert not pane.quit, "an Enter landed on 'No, exit'"
        assert pane.picked == ["Not now"], f"picked {pane.picked}"
        assert pane.typed_into_popup == [], f"text reached a pop-up: {pane.typed_into_popup}"
        assert pane.submitted == ["/model opus", "/effort high", "BRIEFING"]

    def test_the_upsell_with_the_cursor_already_on_not_now(self, live_pane):
        pane, handle = live_pane("UPSELL_NOT_NOW")
        _depart_co(handle)
        assert pane.picked == ["Not now"]
        assert pane.bytes[0] == b"\r", "the cursor was already on 'Not now': Enter, no arrows"
        assert pane.typed_into_popup == []

    def test_an_unknown_menu_gets_NO_byte_and_the_boot_gate_refuses(self, live_pane):
        from conveyor_engine import panes
        pane, handle = live_pane("UNKNOWN", popup_state="ASKING")
        with pytest.raises(panes.PopupRefused) as exc:
            _depart_co(handle)
        assert pane.bytes == [], f"bytes reached an unknown pop-up: {pane.bytes}"
        line = exc.value.line()
        assert "does not recognise" in line and "Turn on the experimental memory sync?" in line
        assert exc.value.stage == "the boot gate"

    def test_a_send_into_an_unknown_menu_is_refused_by_the_send_gate(self, live_pane):
        from conveyor_engine import panes
        pane, handle = live_pane("UNKNOWN", popup_state="ASKING")
        r = panes.LiveTransport().send(handle, "Your turn: continue", kind="turn")
        assert r["ok"] is False and r["popup"]["state"] == "unknown"
        assert pane.bytes == []


class TestFunnel:
    def test_automated_text_into_an_unknown_menu_is_refused_human_text_is_not(self, live_pane):
        from observatory import actions
        pane, _h = live_pane("UNKNOWN")
        r = actions.send_to_pane_by_id("fake-claude", text="hello", enter=True)
        assert r["ok"] is False and r["popup_guard"] == "refused" and pane.bytes == []
        r = actions.send_to_pane_by_id("fake-claude", key="enter")
        assert r["ok"] is False and pane.bytes == []
        # a PERSON's input is never refused (the operator may answer that menu on purpose)
        r = actions.send_to_pane_by_id("fake-claude", text="2", source="sendbox")
        assert r["ok"] is True and pane.bytes, "human input must reach the pane"
        assert "popup_warning" in r

    def test_enter_into_the_upsell_only_once_the_cursor_is_on_not_now(self, live_pane):
        from observatory import actions
        pane, _h = live_pane("UPSELL")
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.picked == []
        assert actions.send_to_pane_by_id("fake-claude", keys=["down", "enter"])["ok"] is True
        assert pane.picked == ["Not now"]


# ======================================================================== the departure
class TestDeparture:
    def test_an_unknown_popup_at_the_co_boot_gate_refuses_and_the_card_stays_on_rails(
            self, tmp_path, monkeypatch):
        import importlib

        import train_store as ts
        from conveyor_engine import (departure, panel_error_antigravity as panel_error, panes,
                                     preflight, runs, transitions, workspace)

        monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
        monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "runs"))
        monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE", str(tmp_path / "slot.json"))
        (tmp_path / "train").mkdir()
        importlib.reload(ts)
        ts._cards_dir().mkdir(parents=True, exist_ok=True)
        card = {"slug": "pop", "title": "pop", "status": "on_rails", "sealed": True,
                "repo_path": str(tmp_path), "order": 0, "spec": "x",
                "loadout": {"CO": {"agent": "claude", "model": "opus", "effort": "high"}}}
        ts._card_file("pop").write_text(json.dumps(card), encoding="utf-8")

        monkeypatch.setattr(preflight, "check_departure",
                            lambda *_a, **_k: preflight.PreflightResult(runtime="claude",
                                                                         state="clean"))
        wt = tmp_path / "wt"
        wt.mkdir()
        monkeypatch.setattr(workspace, "prepare", lambda *_a, **_k: workspace.WorkspacePlan(
            path=str(wt), branch="train/x", is_worktree=True, repo_root=str(tmp_path),
            base_ref="HEAD"))
        torn: list = []
        monkeypatch.setattr(workspace, "teardown", lambda plan, **kw: torn.append(kw) or {})
        departed: list = []
        monkeypatch.setattr(transitions, "depart", lambda *a, **k: departed.append(a))
        closed: list = []

        class _T:
            def close(self, h):
                closed.append(h.session_id)
                return {"ok": True}
        monkeypatch.setattr(panes, "LiveTransport", _T)
        handle = panes.PaneHandle(role="CO", runtime="claude", session_id="co-1", cwd=str(wt))
        view = popups.detect(UNKNOWN, "claude")

        def _boot(*_a, **_k):
            raise panes.PopupRefused("CO", handle, view, "the boot gate")
        monkeypatch.setattr(panes, "spawn_and_brief_role", _boot)

        status, run_id = departure.depart_and_run(ts.read_card("pop"), run_id=runs.new_run_id(),
                                                  lane=1)
        assert status.startswith("refused: pop-up guard"), status
        assert "Turn on the experimental memory sync?" in status, "the refusal quotes the screen"
        assert departed == [], "the card must never leave the rails"
        assert ts.read_card("pop")["status"] == "on_rails"
        assert closed == ["co-1"], "the CO pane is closed by its own id"
        assert torn and torn[0].get("keep_branch") is False
        assert runs.read_run(run_id)["status"] == "aborted"
        slot = panel_error.read()
        assert slot["kind"] == "popup_refused" and "does not recognise" in slot["detail"]


# ======================================================================= mid-run: HELD
class TestMidRunHold:
    def test_a_popup_on_a_turn_prompt_holds_the_run_and_a_ruling_resumes_it(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, _engine, operator_rules
        from test_conveyor_loop import _depart, _write_card

        _write_card(ts, "popmid")
        rid = "2026-11-12_0901"
        _depart(env_loop, "popmid", rid)
        refusal = {"ok": False, "sent": False, "popup": {"state": "unknown", "screen": "X"},
                   "error": "refused (turn): the claude pane AU-1 is showing a pop-up the suite "
                            "does not recognise — nothing was typed into it · the pane showed: "
                            "Turn on the experimental memory sync?"}

        class _Drv(HoldDriver):
            first = True

            def nudge(self, role, text):
                if role == "AU" and _Drv.first:
                    _Drv.first = False
                    self.calls.append((role, "<refused by the pop-up guard>"))
                    return refusal
                return super().nudge(role, text)

        held: list = []
        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                         "SU": [("verdict", "PASS", "branch-ready")]})
        sleep = OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: answered it"),
                           probe=lambda: held.append(runs.get_hold(rid)))
        status = _engine(env_loop, "popmid", rid, drv, sleep=sleep).run()

        assert status == loop.SHIPPED
        assert held, "the run never went HELD"
        q = held[0]["question"]
        assert "pop-up guard" in q and "AU" in q.upper() and "experimental memory sync" in q
        assert "trainctl rule popmid" in q
        assert held[0]["source"] == "popup" and held[0]["to"] == "AU"
        assert [r for r, _ in drv.calls] == ["CO", "AU", "AU", "SU"]
        # the AU's next turn carries the ruling, never the guard's screen dump (run 2026-11-18_0048:
        # the dump made the turn too long for agy's box and the guard refused it again)
        resumed = drv.calls[2][1]
        assert "answered it" in resumed and "ENGINE ERROR" in resumed
        assert "experimental memory sync" not in resumed and "pop-up guard" not in resumed


@pytest.fixture
def env_loop(tmp_path, monkeypatch):
    from test_conveyor_loop import env as _env_fixture  # noqa: F401 — same setup, inlined below
    import importlib

    import train_store as ts
    from observatory import config
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    importlib.reload(ts)
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 120.0)
    return tmp_path


#: A mid-turn test's sensor answers at most this many polls. The guard HOLDs on the second
#: non-busy poll that shows the same pop-up — a few polls in all. A loop that keeps polling a pane
#: parked on a pop-up has REGRESSED: "ASKING" suspends the turn timeout, the test's sleep is a
#: no-op, and without this cap it spins until the 24 h operator-wait backstop. A regression must
#: FAIL here, not hang the gate (the rework #4 revert check hung for hours on exactly that).
_MAX_TURN_POLLS = 50


def _poll_capped(n: int) -> None:
    if n > _MAX_TURN_POLLS:
        raise AssertionError(f"_run_turn polled the sensor {n} times without returning 'popup': "
                             "the pane is parked on a pop-up and the guard did not HOLD")


# ==================================================================== the settings-drift alarm
class TestSettingsDrift:
    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".codex").mkdir()
        return tmp_path

    def test_the_incident_key_is_named_with_its_plain_value(self, home):
        from conveyor_engine import settings_drift as d
        s = home / ".claude" / "settings.json"
        s.write_text(json.dumps({"theme": "dark", "model": "sonnet"}))
        before = d.take(["claude"])
        s.write_text(json.dumps({"theme": "dark", "model": "opus", "tui": "fullscreen",
                                 "effortLevel": "high"}))
        lines = d.drift_lines(before, d.take(["claude"]), stage="CO boot + setup")
        assert lines == ['⚠ settings drift: claude "tui" added (unset → "fullscreen") in '
                         '~/.claude/settings.json during CO boot + setup — not written by the train']

    def test_secret_like_keys_are_named_but_their_values_never_shown(self, home):
        from conveyor_engine import settings_drift as d
        s = home / ".claude" / "settings.json"
        s.write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-old"}, "apiKeyHelper": "a"}))
        before = d.take(["claude"])
        s.write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-NEW-SECRET"},
                                 "apiKeyHelper": "b", "theme": "x" * 500}))
        out = "\n".join(d.drift_lines(before, d.take(["claude"]), stage="SU boot"))
        assert "env.ANTHROPIC_API_KEY" in out and "apiKeyHelper" in out
        assert "sk-" not in out and '"b"' not in out and "xxxx" not in out
        assert out.count("value hidden") == 3

    def test_the_trains_own_writes_and_cli_bookkeeping_are_not_drift(self, home, tmp_path):
        from conveyor_engine import settings_drift as d
        (home / ".claude.json").write_text(json.dumps({"numStartups": 1, "projects": {},
                                                       "autoUpdates": True}))
        (home / ".codex" / "config.toml").write_text('model = "a"\n')
        before = d.take(["claude", "codex"])
        (home / ".claude.json").write_text(json.dumps({"numStartups": 2, "projects": {"/w": {}},
                                                       "fullscreenUpsellSeenCount": 1,
                                                       "fullscreenBootPending": {"9847": {
                                                           "host": "h", "version": "2.1.322"}},
                                                       "fullscreenBootStrikes": {"count": 1},
                                                       "fullscreenAutoDisabled": {
                                                           "at": 1, "strikes": 3,
                                                           "version": "2.1.322"},
                                                       "autoUpdates": True}))
        (home / ".codex" / "config.toml").write_text(
            'model = "b"\nmodel_reasoning_effort = "high"\n'
            '[projects."/w/wt"]\ntrust_level = "trusted"\n'
            '[tui.model_availability_nux]\n"gpt-x" = 2\n')
        assert d.drift_lines(before, d.take(["claude", "codex"]), stage="AU boot",
                             cwds=["/w/wt"]) == []

    # -- codex trusts the REPOSITORY ROOT, not the worktree (2026-11-27, cloud Apple Silicon Mac:
    # the first train run in a fresh repo raised "Departure needs calibration") ------------------
    @staticmethod
    def _repo_with_train_worktree(tmp_path):
        import subprocess
        repo = tmp_path / "game"
        repo.mkdir()
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid"]
        subprocess.run(git + ["init", "-q", "-b", "main", str(repo)], check=True)
        (repo / "README.md").write_text("x\n")
        subprocess.run(git + ["-C", str(repo), "add", "."], check=True)
        subprocess.run(git + ["-C", str(repo), "commit", "-qm", "init"], check=True)
        wt = repo / ".train-worktrees" / "2026-11-27_0001"
        subprocess.run(git + ["-C", str(repo), "worktree", "add", "-q", "-b", "train/x", str(wt)],
                       check=True)
        return repo, wt

    def test_codex_trust_for_the_worktrees_own_repo_root_is_not_drift(self, home, tmp_path):
        from conveyor_engine import settings_drift as d
        repo, wt = self._repo_with_train_worktree(tmp_path)
        cfg = home / ".codex" / "config.toml"
        cfg.write_text('model = "a"\n')
        before = d.take(["codex"])
        # json.dumps escapes a Windows path's backslashes, which a bare TOML "..." would not.
        cfg.write_text(f'model = "a"\n[projects.{json.dumps(os.path.realpath(repo))}]\n'
                       'trust_level = "trusted"\n')
        assert d.drift_lines(before, d.take(["codex"]), stage="CO boot + setup",
                             cwds=[str(wt)]) == []

    def test_codex_trust_for_a_folder_outside_the_panes_repo_is_still_drift(self, home, tmp_path):
        from conveyor_engine import settings_drift as d
        _, wt = self._repo_with_train_worktree(tmp_path)
        cfg = home / ".codex" / "config.toml"
        cfg.write_text('model = "a"\n')
        before = d.take(["codex"])
        cfg.write_text('model = "a"\n[projects."/somewhere/else"]\ntrust_level = "trusted"\n')
        lines = d.drift_lines(before, d.take(["codex"]), stage="CO boot", cwds=[str(wt)])
        assert len(lines) == 1 and '"/somewhere/else"' in lines[0]

    def test_a_settings_change_in_claude_json_is_drift(self, home):
        from conveyor_engine import settings_drift as d
        (home / ".claude.json").write_text(json.dumps({"autoUpdates": True}))
        before = d.take(["claude"])
        (home / ".claude.json").write_text(json.dumps({"autoUpdates": False}))
        assert d.drift_lines(before, d.take(["claude"]), stage="CO boot") == [
            '⚠ settings drift: claude "autoUpdates" changed (true → false) in ~/.claude.json '
            'during CO boot — not written by the train']

    # -- antigravity's trust list (2026-11-18: every fresh worktree raised "Departure needs
    # calibration" because answering agy's trust question appends the folder to a LIST) --------
    _AGY = ".gemini/antigravity-cli/settings.json"
    _WT = "/home/u/proj/.train-worktrees/2026-11-18_0045"

    def _agy(self, home, trusted, **extra):
        p = home / self._AGY
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"model": "Gemini 4 Hydrogen", **extra,
                                 **({} if trusted is None else {"trustedWorkspaces": trusted})}))

    def test_agy_trust_answer_for_the_panes_own_folder_is_not_drift(self, home):
        from conveyor_engine import settings_drift as d
        self._agy(home, ["/home/u/old"])
        before = d.take(["antigravity"])
        self._agy(home, ["/home/u/old", self._WT])
        assert d.drift_lines(before, d.take(["antigravity"]), stage="CO boot + setup",
                             cwds=[self._WT]) == []
        # the first trust answer ever: the list did not exist yet
        self._agy(home, None)
        before = d.take(["antigravity"])
        self._agy(home, [self._WT + "/"])
        assert d.drift_lines(before, d.take(["antigravity"]), stage="CO boot",
                             cwds=[self._WT]) == []

    @pytest.mark.parametrize("old, new, why", [
        (["/home/u/old"], ["/home/u/old", "/home/u/other"], "a folder that is not the pane's"),
        (["/home/u/old"], ["/home/u/proj/.train-worktrees/2026-11-18_0045"] , "an entry removed"),
        (["/home/u/old"], ["/home/u/old", "/home/u/proj/.train-worktrees/2026-11-18_0045",
                           "/home/u/other"], "the pane's folder AND another"),
        (["/home/u/old"], "/home/u/proj/.train-worktrees/2026-11-18_0045", "no longer a list"),
    ])
    def test_agy_trust_list_changes_the_train_did_not_make_are_still_drift(self, home, old, new,
                                                                           why):
        from conveyor_engine import settings_drift as d
        self._agy(home, old)
        before = d.take(["antigravity"])
        self._agy(home, new)
        lines = d.drift_lines(before, d.take(["antigravity"]), stage="CO boot", cwds=[self._WT])
        assert len(lines) == 1 and '"trustedWorkspaces"' in lines[0], why
        assert "value hidden" in lines[0] and "/home/u" not in lines[0], "folders are never printed"

    def test_agy_trust_list_growth_without_a_pane_folder_is_drift(self, home):
        from conveyor_engine import settings_drift as d
        self._agy(home, [])
        before = d.take(["antigravity"])
        self._agy(home, [self._WT])
        assert len(d.drift_lines(before, d.take(["antigravity"]), stage="pre-flight")) == 1

    def test_agy_other_keys_beside_a_trust_answer_are_still_drift(self, home):
        from conveyor_engine import settings_drift as d
        self._agy(home, [], colorScheme="dark")
        before = d.take(["antigravity"])
        self._agy(home, [self._WT], colorScheme="light")
        lines = d.drift_lines(before, d.take(["antigravity"]), stage="CO boot", cwds=[self._WT])
        assert len(lines) == 1 and '"colorScheme"' in lines[0]

    def test_agy_model_and_effort_the_train_sets_are_not_drift(self, home):
        # agy saves the /model pick and the /effort level as ONE "model" string; the train's own
        # `/model Gemini 4 Argon` + `/effort high` must not raise "Departure needs calibration"
        from conveyor_engine import settings_drift as d
        self._agy(home, [self._WT])
        before = d.take(["antigravity"])
        self._agy(home, [self._WT], model="Gemini 4 Argon (High)")
        assert d.drift_lines(before, d.take(["antigravity"]), stage="CO boot + setup",
                             cwds=[self._WT]) == []

    def test_reading_never_writes(self, home):
        from conveyor_engine import settings_drift as d
        s = home / ".claude" / "settings.json"
        s.write_text('{"tui": "default"}')
        st = os.stat(s)
        d.take(["claude", "codex"])
        assert os.stat(s).st_mtime_ns == st.st_mtime_ns and s.read_text(encoding="utf-8") == '{"tui": "default"}'


# ================================================================ W3: the claude pre-flight
class TestClaudePreflight:
    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch):
        from conveyor_engine import preflight
        monkeypatch.setattr(preflight, "_POLL_S", 0.0)
        monkeypatch.setattr(preflight, "_BOOT_MAX_S", 5.0)
        monkeypatch.setattr(preflight.time, "sleep", lambda *_a, **_k: None)
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": True, "live": 1, "max": 32})

    def _transport(self, *screens):
        from test_conveyor_preflight import FakeTransport
        return FakeTransport(list(screens))

    def test_trust_then_upsell_are_answered_on_the_scratch_pane_and_a_clean_prompt_passes(self):
        from conveyor_engine import preflight
        t = self._transport(TRUST, TRUST, TRUST_MOVED, TRUST_MOVED, UPSELL, UPSELL,
                            UPSELL_ON_NOT_NOW, UPSELL_ON_NOT_NOW, IDLE)
        r = preflight._claude_preflight(t)
        assert r.ok and r.state == "clean", r.line()
        assert t.keys_sent == ["down", "enter", "down", "enter"]
        assert "claude-fullscreen-renderer-upsell" in r.detail
        assert t.spawns[0]["runtime"] == "claude" and t.spawns[0]["role"] == "preflight"
        assert ("close", "fake:0") in t.actions, "the scratch pane is closed by its own id"

    def test_an_unknown_popup_refuses_the_departure_with_no_key_sent(self):
        from conveyor_engine import preflight
        t = self._transport(UNKNOWN)
        r = preflight._claude_preflight(t)
        assert not r.ok and r.state == "unknown_screen"
        assert t.keys_sent == [], "NOT ONE key may reach a pop-up we do not know"
        assert "Turn on the experimental memory sync?" in r.line()
        assert ("close", "fake:0") in t.actions

    def test_a_clean_prompt_passes_without_a_keystroke(self):
        from conveyor_engine import preflight
        t = self._transport(IDLE)
        r = preflight._claude_preflight(t)
        assert r.ok and t.keys_sent == []
        assert r.line() == "pre-flight claude: ✓ clean prompt — departing"

    def test_check_departure_runs_it_for_a_claude_card_before_anything_else(self):
        from conveyor_engine import preflight
        t = self._transport(UNKNOWN)
        card = {"slug": "c", "loadout": {"CO": {"agent": "claude"}}}
        r = preflight.check_departure(card, transport=t)
        assert not r.ok and r.runtime == "claude" and t.keys_sent == []


# ============================================ mid-run: a pop-up at a LAZY spawn holds the run
class TestLazySpawnHold:
    def test_a_popup_at_the_auditors_boot_holds_and_the_SAME_pane_is_briefed_after_the_ruling(
            self, env_loop, monkeypatch):
        import train_store as ts
        from conveyor_engine import loop, panes, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, _engine, operator_rules
        from test_conveyor_loop import _depart, _write_card

        _write_card(ts, "poplazy")
        rid = "2026-11-12_0902"
        _depart(env_loop, "poplazy", rid)
        drv = HoldDriver(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                               "SU": [("verdict", "PASS", "branch-ready")]})
        au_pane = panes.PaneHandle(role="AU", runtime="codex", session_id="au-1", cwd="/w")
        calls: list = []
        booting: list = []

        def fake_spawn(role, card, ctx, transport, briefing_for=None, **kw):
            calls.append((role, kw.get("handle")))
            if role == "AU" and kw.get("handle") is None:
                raise panes.PopupRefused("AU", au_pane, popups.detect(UNKNOWN, ""),
                                         "the boot gate")
            booting.append(role)               # the bootstrap IS its turn: it acts once booted
            return kw.get("handle") or panes.PaneHandle(role=role, runtime="claude",
                                                        session_id=f"{role}-1", cwd="/w")
        monkeypatch.setattr(panes, "spawn_and_brief_role", fake_spawn)

        held: list = []
        operator = OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: done"),
                              probe=lambda: held.append(runs.get_hold(rid)))

        def sleep(*a):                         # the operator, and panes that act AFTER their turn
            operator(*a)
            while booting:
                drv._respond(booting.pop(0))

        eng = _engine(env_loop, "poplazy", rid, drv, sleep=sleep)
        eng.transport = object()               # a transport exists: panes spawn lazily
        assert eng.run() == loop.SHIPPED, runs.log_path(rid).read_text(encoding="utf-8")
        assert held and held[0]["to"] == "AU" and held[0]["source"] == "popup"
        assert "experimental memory sync" in held[0]["question"]
        au_calls = [h for r, h in calls if r == "AU"]
        assert au_calls == [None, au_pane], "after the ruling the SAME pane is briefed, not a new one"
        assert runs.get_panes(rid).get("AU") == "au-1"


# ================================================================== audit rework #1 regressions
class TestAuditRework1:
    """Each test is one reproduction from the auditor's NEEDS_FIX (run 2026-11-12_0002)."""

    def test_a_numbered_menu_with_no_cursor_and_no_footer_is_UNKNOWN(self):
        assert popups.detect(BARE_LIST, "claude").state == "unknown"

    def test_the_funnel_writes_nothing_into_it(self, live_pane):
        from observatory import actions
        pane, _h = live_pane("BARE_LIST")
        r = actions.send_to_pane_by_id("fake-claude", text="/model opus", enter=True)
        assert r["ok"] is False and r["popup"]["state"] == "unknown"
        assert pane.bytes == [], f"wrote {pane.bytes}"

    def test_a_numbered_plan_above_an_idle_prompt_is_not_a_popup(self):
        assert popups.detect(" Plan:\n 1. Fix it\n 2. Test it\n kimi >\n (ready)", "kimi").state == "none"
        assert popups.detect("⏺ Plan:\n  1. Fix it\n  2. Test it\n" + "\n".join(IDLE.splitlines()[5:]),
                             "claude").state == "none"

    def test_every_write_is_rechecked_a_second_enter_never_reaches_a_follow_up_menu(self, live_pane):
        """keys=[enter, enter]: the first Enter answers the upsell ("Not now", cursor verified on
        screen), claude then draws an UNKNOWN menu — the second Enter must not reach it."""
        from observatory import actions
        pane, _h = live_pane("UPSELL_NOT_NOW", after_not_now="UNKNOWN")
        r = actions.send_to_pane_by_id("fake-claude", keys=["enter", "enter"])
        assert pane.picked == ["Not now"], pane.picked
        assert pane.bytes == [b"\r"], f"the second Enter reached the unknown menu: {pane.bytes}"
        assert r["ok"] is False and r["popup"]["state"] == "unknown" and r["sent"] is True

    def test_down_then_enter_is_judged_on_the_REAL_cursor(self, live_pane, monkeypatch):
        """A menu that ignores the arrow (a redraw undid it): the Enter is refused, because the
        cursor on screen is still on "Yes, try it" — no predicted cursor."""
        from observatory import actions
        pane, _h = live_pane("UPSELL")
        real_write = pane.write
        monkeypatch.setattr(pane, "write", lambda data: None if data == b"\x1b[B"
                            else real_write(data))
        r = actions.send_to_pane_by_id("fake-claude", keys=["down", "enter"])
        assert r["ok"] is False and pane.picked == []

    def test_an_unreadable_screen_refuses_automated_input_but_not_a_person(self, live_pane,
                                                                           monkeypatch):
        from observatory import actions, holo_terminal
        pane, _h = live_pane("IDLE")

        def _boom(*_a, **_k):
            raise RuntimeError("ptyd render failed")
        monkeypatch.setattr(holo_terminal, "capture", _boom)
        monkeypatch.setattr(holo_terminal, "capture_checked", _boom)
        r = actions.send_to_pane_by_id("fake-claude", key="enter")
        assert r["ok"] is False and r["popup"]["state"] == "unreadable" and pane.bytes == []
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: None)
        r = actions.send_to_pane_by_id("fake-claude", key="enter")
        assert r["ok"] is False and r["popup"]["state"] == "unreadable" and pane.bytes == []
        r = actions.send_to_pane_by_id("fake-claude", text="hi", source="sendbox")
        assert r["ok"] is True and pane.bytes, "a person's input stays usable"

    def test_a_qwen_upsell_sharing_the_picker_footer_stays_UNKNOWN(self):
        v = popups.detect(QWEN_UPSELL, "qwen")
        assert v.state == "unknown", v.id
        assert popups.automated_send_refusal(v, keys=("Enter",))

    def test_every_picker_is_identified_by_more_than_its_footer(self):
        """A picker entry needs at least one phrase that is NOT a key-hint footer — an upsell can
        reuse any CLI's standard footer."""
        for p in popups.CATALOGUE:
            if p.kind != popups.PICKER:
                continue
            identity = [m for m in p.match if not popups.FOOTER_RE.match(m)
                        and m.lower() not in ("enter to select", "esc to close", "enter select")]
            assert identity, f"{p.id} is matched by its footer alone: {p.match}"

    @pytest.mark.parametrize("path", sorted((_FIX / "screens").glob("*.txt")), ids=lambda p: p.name)
    def test_ordinary_session_screens_never_read_as_a_popup(self, path):
        screen = path.read_text(encoding="utf-8", errors="replace")
        v = popups.detect(screen, path.name.split("_")[0])
        if path.name in _SCREENS_WITH_A_DRAFT:   # audit rework #6: unowned typed text fails closed
            assert v.state == "unknown" and v.draft.startswith(_SCREENS_WITH_A_DRAFT[path.name])
        else:
            assert v.state == "none"


class TestMidTurnPopup:
    """A pop-up that appears AFTER the turn prompt went in (the agent was working) HOLDs the run."""

    def test_run_turn_returns_popup_for_an_unknown_menu_that_holds_still(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        _write_card(ts, "popturn")
        rid = "2026-11-12_0903"
        _depart(env_loop, "popturn", rid)

        class _Drv(ScriptDriver):
            def tail(self, role):
                return UNKNOWN if role == "CO" else ""

        class _Sensor:
            n = 0

            def is_done_with_turn(self, pane, now, *, settle_s=None):
                _Sensor.n += 1                   # settled for the prompt, then works, then a modal
                _poll_capped(_Sensor.n)
                if _Sensor.n == 1:
                    return (True, "IDLE")
                return (False, "PROCESSING" if _Sensor.n < 4 else "ASKING")

        drv = _Drv(rid, {"CO": [], "AU": [], "SU": []})
        eng = _engine(env_loop, "popturn", rid, drv, sleep=lambda *_a: None)
        eng.sensor = _Sensor()
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup", (outcome, text)
        assert "mid-turn" in text and "Turn on the experimental memory sync?" in text
        assert loop  # noqa — imported for the module under test

    def test_the_whole_loop_goes_HELD_and_a_ruling_resumes_it(self, env_loop):
        import train_store as ts
        from conveyor_engine import loop, runs
        from test_conveyor_hold_resume import HoldDriver, OperatorAt, _engine, operator_rules
        from test_conveyor_loop import _depart, _write_card

        _write_card(ts, "popturn2")
        rid = "2026-11-12_0904"
        _depart(env_loop, "popturn2", rid)
        state = {"popup": False, "co_nudges": 0}

        class _Drv(HoldDriver):
            def nudge(self, role, text):
                if role == "CO":
                    state["co_nudges"] += 1
                    if state["co_nudges"] == 1:          # the prompt lands, then a modal appears
                        self.calls.append((role, text))
                        state["popup"] = True
                        return {"ok": True, "sent": True}
                return super().nudge(role, text)

            def tail(self, role):
                return UNKNOWN if (role == "CO" and state["popup"]) else ""

        class _Sensor:
            def is_done_with_turn(self, pane, now, *, settle_s=None):
                return (False, "ASKING") if state["popup"] else (True, "IDLE")

        held: list = []

        def _rule():
            state["popup"] = False                       # the operator answered it by hand
            operator_rules(rid, "OPERATOR RULING: answered the pop-up")

        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")],
                         "SU": [("verdict", "PASS", "branch-ready")]})
        eng = _engine(env_loop, "popturn2", rid, drv,
                      sleep=OperatorAt(rid, _rule, probe=lambda: held.append(runs.get_hold(rid))))
        eng.sensor = _Sensor()
        assert eng.run() == loop.SHIPPED, runs.log_path(rid).read_text(encoding="utf-8")
        assert held and held[0]["source"] == "popup" and held[0]["to"] == "CO"
        assert "mid-turn" in held[0]["question"]
        assert "Turn on the experimental memory sync?" in held[0]["question"]
        assert state["co_nudges"] == 2, "after the ruling the turn prompt is sent again"
        # an ENGINE ERROR, never a HOLD: the train failed to drive the pane (operator 2026-11-18)
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert "ENGINE ERROR (needs a code fix) — the train could not drive the coder pane" in log_text
        assert "HOLD — the run WAITS" not in log_text
        assert "docs/reference/POPUP_GUARD.md" in held[0]["question"]


class TestSettingsDriftRework:
    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("HERMES_HOME", raising=False)
        return tmp_path

    def test_every_configured_runtime_has_a_settings_source(self):
        from conveyor_engine import settings_drift as d
        cfg = json.loads((pathlib.Path(__file__).resolve().parents[1] / "train"
                          / "agent_config.json").read_text(encoding="utf-8"))
        assert set(cfg["agents"]) <= set(d.SOURCES), set(cfg["agents"]) - set(d.SOURCES)

    def test_hermes_config_yaml_is_fingerprinted(self, home, monkeypatch):
        from conveyor_engine import settings_drift as d
        (home / ".hermes").mkdir()
        cfg = home / ".hermes" / "config.yaml"
        cfg.write_text("model:\n  default: a\n  provider: p\ntheme: dark\n", encoding="utf-8")
        before = d.take(["hermes"])
        assert set(before.files["hermes"]["~/.hermes/config.yaml"]) == {
            "model.default", "model.provider", "theme"}
        cfg.write_text("model:\n  default: b\n  provider: q\ntheme: light\n", encoding="utf-8")
        assert d.drift_lines(before, d.take(["hermes"]), stage="AU boot") == [
            '⚠ settings drift: hermes "theme" changed ("dark" → "light") in ~/.hermes/config.yaml '
            'during AU boot — not written by the train']
        alt = home / "hh"
        alt.mkdir()
        (alt / "config.yaml").write_text("theme: x\n", encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(alt))
        assert set(d.take(["hermes"]).files["hermes"]["~/.hermes/config.yaml"]) == {"theme"}

    def test_a_key_merely_NAMED_like_model_is_not_exempted(self, home):
        from conveyor_engine import settings_drift as d
        (home / ".config" / "opencode").mkdir(parents=True)
        f = home / ".config" / "opencode" / "opencode.json"
        f.write_text(json.dumps({"env": {"modelApiKey": "a"}}), encoding="utf-8")
        before = d.take(["opencode"])
        f.write_text(json.dumps({"env": {"modelApiKey": "SECRET-b"}}), encoding="utf-8")
        lines = d.drift_lines(before, d.take(["opencode"]), stage="CO boot")
        assert len(lines) == 1 and "env.modelApiKey" in lines[0] and "value hidden" in lines[0]
        assert "SECRET" not in lines[0]

    def test_a_refused_boot_is_still_compared(self, home, env_loop, monkeypatch):
        import train_store as ts
        from conveyor_engine import panes, runs
        from test_conveyor_hold_resume import HoldDriver, _engine
        from test_conveyor_loop import _depart, _write_card

        (home / ".claude").mkdir()
        s = home / ".claude" / "settings.json"
        s.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
        _write_card(ts, "popdrift")
        rid = "2026-11-12_0905"
        _depart(env_loop, "popdrift", rid)
        pane = panes.PaneHandle(role="AU", runtime="codex", session_id="au-9", cwd="/w")

        def boot(role, *a, **k):              # the CLI writes a setting, then shows a pop-up
            s.write_text(json.dumps({"theme": "dark", "tui": "fullscreen"}), encoding="utf-8")
            raise panes.PopupRefused(role, pane, popups.detect(UNKNOWN, ""), "the boot gate")
        monkeypatch.setattr(panes, "spawn_and_brief_role", boot)
        eng = _engine(env_loop, "popdrift", rid, HoldDriver(rid, {}), sleep=lambda *_a: None)
        eng.transport = panes.LiveTransport()
        with pytest.raises(panes.PopupRefused):
            eng._spawn_and_brief("AU", lambda *_a: "brief")
        log = runs.log_path(rid).read_text(encoding="utf-8")
        assert ('settings drift: claude "tui" added (unset → "fullscreen") in '
                '~/.claude/settings.json during auditor boot (refused at the boot gate)') in log



# ================================================================== audit rework #2 regressions
TALL_UNKNOWN = "\n".join(["", "  /home/user/project   opencode 1.18"][:1] + [""] * 138
                          + ["─" * 100] + UNKNOWN.splitlines()[6:] + [""] * 150
                          + ["  /home/user/project   opencode 1.18"])
BARE_SELECTOR = "\n".join(UPSELL.splitlines()[:5] + [
    "", "  Enable experimental memory sync?", "", "  ❯ Yes, sync it", "    Not this time"])


class TestAuditRework2:
    def test_a_real_transport_read_failure_refuses_and_a_blank_read_does_not(self, monkeypatch):
        """The REAL capture_checked + ptyd_client.snapshot_checked, with only the HTTP client faked:
        a timeout / a non-200 is UNREADABLE (refused); a 200 with a blank screen is readable."""
        import httpx
        from observatory import actions, holo_terminal, ptyd_client
        writes: list = []
        monkeypatch.setattr(ptyd_client, "input",
                            lambda sid, data, **_k: writes.append(data) or {"ok": True})
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "p9", "command": "claude", "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)

        class _Resp:
            def __init__(self, code, body):
                self.status_code, self._b = code, body

            def json(self):
                return self._b

        def _client(get):
            return type("C", (), {"get": staticmethod(get)})()

        def _timeout(*_a, **_k):
            raise httpx.ReadTimeout("timed out")
        for get in (_timeout, lambda *_a, **_k: _Resp(500, {}), lambda *_a, **_k: _Resp(404, {})):
            monkeypatch.setattr(ptyd_client, "_c", lambda get=get: _client(get))
            r = actions.send_to_pane_by_id("p9", key="enter")
            assert r["ok"] is False and r["popup"]["state"] == "unreadable", r
        assert writes == [], f"an automated key went in over an unreadable screen: {writes}"
        monkeypatch.setattr(ptyd_client, "_c",
                            lambda: _client(lambda *_a, **_k: _Resp(200, {"bytes": ""})))
        assert actions.send_to_pane_by_id("p9", key="enter")["ok"] is True and writes == [b"\r"]

    def test_the_funnel_reads_the_WHOLE_screen(self, live_pane, monkeypatch):
        from observatory import actions, holo_terminal
        _pane, _h = live_pane("IDLE")
        asked: list = []
        monkeypatch.setattr(holo_terminal, "capture_checked",
                            lambda _sid, lines=None: asked.append(lines) or "")
        actions.send_to_pane_by_id("fake-claude", key="enter")
        assert asked == [None], "the guard must read the whole visible screen, not a tail"

    def test_a_TALL_pane_menu_far_above_the_bottom_is_seen_by_every_gate(self, live_pane,
                                                                        monkeypatch):
        from conveyor_engine import loop, panes
        from observatory import actions, holo_terminal
        assert popups.detect(TALL_UNKNOWN, "opencode").state == "unknown"
        assert popups.detect("\n".join(TALL_UNKNOWN.splitlines()[-40:]), "opencode").state == "none"
        pane, handle = live_pane("IDLE")
        full = lambda _sid, lines=None: (  # noqa: E731
            "\n".join(TALL_UNKNOWN.splitlines()[-lines:]) if lines else TALL_UNKNOWN)
        monkeypatch.setattr(holo_terminal, "capture", full)
        monkeypatch.setattr(holo_terminal, "capture_checked", full)
        r = actions.send_to_pane_by_id("fake-claude", key="enter")          # the funnel
        assert r["ok"] is False and pane.bytes == []
        h = panes.PaneHandle(role="CO", runtime="opencode", session_id="fake-claude", cwd="/w")
        assert panes.LiveTransport().clear_popups(h).state == "unknown"     # the send / boot gate
        drv = loop.LiveDriver(panes.LiveTransport(), {"CO": h})              # the mid-turn monitor
        assert "experimental memory sync" not in drv.tail("CO")
        assert "experimental memory sync" in drv.screen("CO")

    def test_a_footerless_UNNUMBERED_selector_is_unknown_and_gets_no_byte(self, live_pane,
                                                                          monkeypatch):
        from observatory import actions, holo_terminal
        assert popups.detect(BARE_SELECTOR, "claude").state == "unknown"
        pane, _h = live_pane("IDLE")
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: BARE_SELECTOR)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.bytes == []

    def test_an_input_row_over_a_status_line_is_not_a_selector(self):
        screen = ("• You have 2 usage limit resets available.\n› Explain this codebase\n"
                  "  gpt-5.6-sol high · /tmp/train-calibration-scratch")
        assert popups.detect(screen, "codex").state == "none"

    def test_the_hermes_provider_picker_is_known_and_refuses_text(self, live_pane, monkeypatch):
        """The audit's reproduction: /model opus + Enter were typed into this picker."""
        from observatory import actions, holo_terminal
        screen = (_FIX / "calibration" / "hermes_provider_20261008.txt").read_text(encoding="utf-8")
        v = popups.detect(screen, "hermes")
        assert (v.state, v.id) == ("known", "hermes-provider-picker")
        pane, _h = live_pane("IDLE")
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "fake-claude", "command": "hermes", "alive": True}])
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: screen)
        r = actions.send_to_pane_by_id("fake-claude", text="/model opus", enter=True)
        assert r["ok"] is False and r["popup"]["id"] == "hermes-provider-picker"
        assert pane.bytes == []
        assert actions.send_to_pane_by_id("fake-claude", key="down")["ok"] is True, (
            "the calibration probe's navigation keys still go into a known picker")



# ================================================================== audit rework #3 regressions
#: A stale, ANSWERED trust menu above a different, UNKNOWN menu that is the one waiting.
STALE_TRUST_OVER_UNKNOWN = ("  Previous trust choice:\n  ❯ Yes, I trust this folder\n    No, exit\n\n"
                            "  Enable new sync?\n  ❯ 1. Yes, sync\n    2. No\n"
                            "  Enter to confirm · Esc to cancel")
#: A stale "Select model" header (no cursor of its own) above an unknown menu — ONE cursor in all.
STALE_PICKER_HEADER_OVER_UNKNOWN = (
    "  Select model\n  Switch between Claude models. Your pick becomes the default for new "
    "sessions.\n  Selected Sonnet\n\n  Enable new sync?\n  ❯ 1. Yes, sync\n    2. No\n"
    "  Enter to confirm · Esc to cancel")


def _hermes_with_unknown_overlay() -> str:
    """The committed hermes fixture with ONLY its Model Picker box replaced by an unknown boxed
    menu — the banner above and the persistent composer below are the real ones."""
    lines = (_FIX / "calibration" / "hermes_update_20261008.txt").read_text(
        encoding="utf-8").splitlines()
    top = next(i for i, ln in enumerate(lines) if "Model Picker" in ln)
    bot = next(i for i in range(top, len(lines)) if lines[i].lstrip().startswith("╰"))
    box = ["╭─ New cloud synchronization preference ──────────╮",
           "│                                                 │",
           "│ ❯ 1. Enable cloud sync                          │",
           "│   2. Keep local                                 │",
           "│                                                 │",
           "│ Enter to confirm · Esc to cancel                │",
           "╰─────────────────────────────────────────────────╯"]
    return "\n".join(lines[:top] + box + lines[bot + 1:])


class TestAuditRework3:
    """Only the ACTIVE menu decides: a stale known menu or picker header above (or a persistent
    composer below) never authorises a key into a different, unknown menu."""

    @pytest.mark.parametrize("screen", [STALE_TRUST_OVER_UNKNOWN, STALE_PICKER_HEADER_OVER_UNKNOWN],
                             ids=["stale-trust-rows", "stale-picker-header"])
    def test_a_stale_known_identity_above_an_unknown_menu_is_UNKNOWN(self, screen):
        v = popups.detect(screen, "claude")
        assert v.state == "unknown", (v.state, v.id)
        assert popups.automated_send_refusal(v, keys=("Enter",))

    @pytest.mark.parametrize("screen", [STALE_TRUST_OVER_UNKNOWN, STALE_PICKER_HEADER_OVER_UNKNOWN],
                             ids=["stale-trust-rows", "stale-picker-header"])
    def test_the_answerer_sends_no_key_into_it(self, screen):
        pressed: list = []
        res = popups.answer(lambda: screen, lambda k, v: pressed.append(k), runtime="claude",
                            sleep=lambda _s: None, tries=6)
        assert pressed == [] and res.blocked is not None and res.blocked.state == "unknown"

    @pytest.mark.parametrize("screen", [STALE_TRUST_OVER_UNKNOWN, STALE_PICKER_HEADER_OVER_UNKNOWN],
                             ids=["stale-trust-rows", "stale-picker-header"])
    def test_the_funnel_writes_zero_bytes_into_it(self, screen, live_pane, monkeypatch):
        from observatory import actions, holo_terminal
        pane, _h = live_pane("IDLE")
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: screen)
        for kw in ({"key": "enter"}, {"text": "/model opus", "enter": True}):
            assert actions.send_to_pane_by_id("fake-claude", **kw)["ok"] is False
        assert pane.bytes == []

    def test_an_unknown_overlay_over_hermes_persistent_composer_is_UNKNOWN(self):
        assert popups.detect(_hermes_with_unknown_overlay(), "hermes").state == "unknown"
        # the real picker in the same layout is still the known one
        real = (_FIX / "calibration" / "hermes_update_20261008.txt").read_text(encoding="utf-8")
        assert popups.detect(real, "hermes").id == "hermes-provider-picker"

    def test_quoted_transcript_over_a_persistent_composer_stays_none(self):
        lines = (_FIX / "calibration" / "hermes_update_20261008.txt").read_text(
            encoding="utf-8").splitlines()
        top = next(i for i, ln in enumerate(lines) if "Model Picker" in ln)
        bot = next(i for i in range(top, len(lines)) if lines[i].lstrip().startswith("╰"))
        quoted = ["  The plan:", "  1. Read the fixture", "  2. Fix the detector"]
        screen = "\n".join(lines[:top] + quoted + lines[bot + 1:])
        assert popups.detect(screen, "hermes").state == "none"

    def test_the_hermes_overlay_gets_zero_bytes_from_the_funnel(self, live_pane, monkeypatch):
        from observatory import actions, holo_terminal
        pane, _h = live_pane("IDLE")
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "fake-claude", "command": "hermes", "alive": True}])
        monkeypatch.setattr(holo_terminal, "capture_checked",
                            lambda *_a, **_k: _hermes_with_unknown_overlay())
        r = actions.send_to_pane_by_id("fake-claude", text="/model opus", enter=True)
        assert r["ok"] is False and r["popup"]["state"] == "unknown"
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.bytes == []

    def test_the_hermes_overlay_refuses_the_boot_gate(self, live_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import holo_terminal
        pane, _h = live_pane("IDLE", popup_state="ASKING")
        screen = _hermes_with_unknown_overlay()
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: screen)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: screen)
        h = panes.PaneHandle(role="CO", runtime="hermes", session_id="fake-claude", cwd="/w")
        card = {"slug": "pop", "loadout": {"CO": {"agent": "hermes", "model": "auto",
                                                  "effort": "auto"}}}
        with pytest.raises(panes.PopupRefused):
            panes.spawn_and_brief_role("CO", card, {"run_id": "r", "workspace": "/w"},
                                       panes.LiveTransport(), cfg={"agents": {}}, handle=h,
                                       briefing_for=lambda *_a: "BRIEF")
        assert pane.bytes == []

    def test_the_hermes_overlay_mid_turn_is_a_HOLD(self, env_loop):
        import train_store as ts
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        _write_card(ts, "pophermes")
        rid = "2026-11-12_0906"
        _depart(env_loop, "pophermes", rid)
        card = ts.read_card("pophermes")
        card["loadout"]["CO"] = {"agent": "hermes", "model": "auto", "effort": "auto"}
        ts._card_file("pophermes").write_text(json.dumps(card), encoding="utf-8")

        class _Drv(ScriptDriver):
            def screen(self, role):
                return _hermes_with_unknown_overlay() if role == "CO" else ""

        class _Sensor:
            n = 0

            def is_done_with_turn(self, pane, now, *, settle_s=None):
                _Sensor.n += 1
                _poll_capped(_Sensor.n)
                return (True, "IDLE") if _Sensor.n == 1 else (False, "ASKING")

        eng = _engine(env_loop, "pophermes", rid, _Drv(rid, {"CO": []}), sleep=lambda *_a: None)
        eng.sensor = _Sensor()
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "New cloud synchronization preference" in text


# ================================================================== audit rework #4 regressions
#: Each picker's REAL screen, cut around its rows: (id, fixture, runtime, first row, start of the
#: part kept below the rows — its bottom line / detail panel / closing rule).
_PICKER_CUTS = [
    ("claude-model-picker", "claude_model.txt", "claude", "1. Default", "Enter to set as default"),
    ("claude-effort-picker", "claude_effort.txt", "claude", "Faster", "←/→ to adjust"),
    ("codex-model-picker", "codex_model.txt", "codex", "1. gpt-5.6-sol", "Press enter to confirm"),
    ("codex-reasoning-picker", "codex_effort.txt", "codex", "1. Low", "Press enter to confirm"),
    ("antigravity-model-picker", "antigravity_model.txt", "antigravity",
     "Gemini 3.5 Flash (Medium)", "Keyboard:"),
    ("kimi-model-picker", "kimi_model.txt", "kimi", "K2.7 Coding  ", "Thinking"),
    ("qwen-model-picker", "qwen_model.txt", "qwen", "1. [openai]", "Modality:"),
    ("qwen-effort-picker", "qwen_effort.txt", "qwen", "1. low", "(Use Enter to select"),
    ("hermes-provider-picker", "hermes_provider_20261008.txt", "hermes", "Mixture of Agents",
     "Cancel"),
    ("hermes-model-picker", "hermes_models_anthropic_20261008.txt", "hermes", "claude-fable-5.1",
     "← Back"),
    ("grok-model-picker", "grok_model_20261008.txt", "grok", "Grok 4.7 (current)", "────"),
    ("grok-window-picker", "grok_window_20261008.txt", "grok", "256k (active)", "────"),
    ("grok-effort-picker", "grok_effort_20261008.txt", "grok", "Extra High (active)", "────"),
    ("opencode-model-dialog", "opencode_model_dialog.txt", "opencode", "Search",
     "Connect provider"),
]
#: Another menu — never in the catalogue — drawn where the picker's rows were, in four layouts.
_OTHER_MENU = {
    "numbered": ["  Selected GPT-6.1-Sol", "", "  Enable experimental memory sync?",
                 "  ❯ 1. Yes, sync", "    2. No"],
    "unnumbered": ["  Selected GPT-6.1-Sol", "", "  Enable experimental memory sync?",
                   "  ❯ Yes, sync", "    No"],
    "boxed": ["╭─ Enable experimental memory sync? ──────────╮",
              "│ ❯ 1. Yes, sync                             │",
              "│   2. No                                    │",
              "╰────────────────────────────────────────────╯"],
    "boxed-untitled-unnumbered": ["╭────────────────────────────────────────────╮",
                                  "│ ❯ Yes, sync                                │",
                                  "│   No                                       │",
                                  "╰────────────────────────────────────────────╯"],
}
#: …and the same kinds of menu drawn AFTER a complete, real picker (a newer modal below it).
_FOLLOW_UP = {
    "numbered": ["", "  Enable experimental memory sync?", "  ❯ 1. Yes, sync", "    2. No"],
    "unnumbered-footerless": ["", "  Enable experimental memory sync?", "  ❯ Yes, sync",
                              "    No"],
    "boxed-titled-footerless": ["╭─ New synchronization preference ───────────╮",
                                "│ ❯ Enable synchronization                   │",
                                "│   Keep local                               │",
                                "╰────────────────────────────────────────────╯"],
    "boxed-untitled-footerless": ["╭────────────────────────────────────────────╮",
                                  "│ ❯ Enable synchronization                   │",
                                  "│   Keep local                               │",
                                  "╰────────────────────────────────────────────╯"],
}
#: The standard footers any CLI's menu may reuse (claude, codex, kimi, antigravity, qwen) and every
#: picker's own bottom line.
_FOOTERS = sorted({"Enter to confirm · Esc to cancel", "Press enter to continue",
                   "Press enter to confirm or esc to go back",
                   "↑↓ navigate · Enter select · Esc cancel",
                   "Keyboard: ↑/↓ Navigate  enter Select  esc Go Back",
                   "Enter to select, ↑↓ to navigate, Esc to close",
                   "Enter to set as default · s to use this session only · Esc to cancel",
                   "←/→ to adjust · Enter to confirm · Esc to cancel",
                   "(Use Enter to select, Esc to cancel)", "Connect provider ctrl+a",
                   "Thinking  (←→ to switch)", "Cancel"})


def _picker_lines(name: str) -> list:
    return (_FIX / "calibration" / name).read_text(encoding="utf-8").splitlines()


def _stale_picker_over(pid: str, variant: str) -> tuple:
    """The picker's real screen with its ROWS replaced by another menu; its header above and its
    own bottom line (the footer that menu now shares) kept."""
    _pid, name, rt, first, tail = next(c for c in _PICKER_CUTS if c[0] == pid)
    lines = _picker_lines(name)
    a = next(i for i, ln in enumerate(lines) if first in ln)
    b = next(i for i in range(a + 1, len(lines)) if tail in lines[i])
    return "\n".join(lines[:a] + _OTHER_MENU[variant] + lines[b:]), rt


#: A long menu, all of it visible: the question and row 1 (the cursor) are 30 rows above the bottom.
_BANNER = [" ▐▛███▛█  Claude Code v2.1.322",
           "▝▜██████▀  Sonnet 5.5 with medium effort · Claude Max", " ▝▝   ▝▝   /home/user/project", ""]
LONG_MENU = "\n".join(_BANNER + ["  Choose a new storage policy?", ""] + [
    f"  {'❯' if i == 1 else ' '} {i}. Storage policy option {i}" for i in range(1, 31)])
LONG_UNNUMBERED = "\n".join(_BANNER + ["  Choose a new storage policy?", ""] + [
    f"  {'❯' if i == 1 else ' '} Storage policy option {i}" for i in range(1, 31)])
LONG_SCROLLED = "\n".join(_BANNER + ["  Choose a new storage policy?", ""] + [
    f"  {'❯' if i == 10 else ' '} {i}. Storage policy option {i}" for i in range(5, 35)])
LONG_BOXED = "\n".join(_BANNER + ["╭─ Choose a new storage policy? ─────────────╮"] + [
    f"│ {'❯' if i == 1 else ' '} {i}. Storage policy option {i:<2}                 │"
    for i in range(1, 31)] + ["╰────────────────────────────────────────────╯"])
_LONG = {"numbered": LONG_MENU, "unnumbered": LONG_UNNUMBERED, "scrolled": LONG_SCROLLED,
         "boxed": LONG_BOXED}
#: The audit's exact Codex reproduction: a stale picker header, then an unknown chooser that reuses
#: the picker's own footer — ONE cursor, on the unknown chooser.
CODEX_STALE_SHARED_FOOTER = (
    "  Select Model and Effort\n  Selected GPT-6.1-Sol\n\n  Enable experimental memory sync?\n"
    "› 1. Yes, sync\n  2. No\n  Press enter to confirm or esc to go back")


def _hermes_update_with_follow_up(variant: str) -> str:
    """The committed hermes fixture (picker above its persistent composer) with a newer menu drawn
    between the complete picker box and the composer."""
    lines = _picker_lines("hermes_update_20261008.txt")
    top = next(i for i, ln in enumerate(lines) if "Model Picker" in ln)
    bot = next(i for i in range(top, len(lines)) if lines[i].lstrip().startswith("╰"))
    return "\n".join(lines[:bot + 1] + _FOLLOW_UP[variant] + lines[bot + 1:])


def _funnel_pane(live_pane, monkeypatch, screen: str, command: str = "claude"):
    from observatory import holo_terminal
    pane, _h = live_pane("IDLE")
    monkeypatch.setattr(holo_terminal, "list_panes",
                        lambda: [{"pane_id": "fake-claude", "command": command, "alive": True}])
    monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: screen)
    monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: screen)
    return pane


class TestAuditRework4:
    """The ACTIVE block decides, for every picker, every layout of the other menu, and every length:
    a stale picker header + another menu sharing its footer, a complete picker + a newer menu after
    it, and a long menu whose row 1 is far above the bottom all read UNKNOWN — no automated byte."""

    @pytest.mark.parametrize("cut", _PICKER_CUTS, ids=lambda c: c[0])
    def test_every_cut_fixture_is_its_picker_uncut(self, cut):
        pid, name, rt, _first, _tail = cut
        v = popups.detect("\n".join(_picker_lines(name)), rt)
        assert (v.state, v.id) == ("known", pid)

    @pytest.mark.parametrize("variant", sorted(_OTHER_MENU))
    @pytest.mark.parametrize("pid", [c[0] for c in _PICKER_CUTS])
    def test_a_stale_picker_header_over_another_menu_sharing_its_footer_is_UNKNOWN(
            self, pid, variant, live_pane, monkeypatch):
        from observatory import actions
        screen, rt = _stale_picker_over(pid, variant)
        v = popups.detect(screen, rt)
        assert v.state == "unknown", (pid, variant, v.id, v.excerpt)
        assert popups.automated_send_refusal(v, keys=("Enter",))
        pane = _funnel_pane(live_pane, monkeypatch, screen, command=rt)
        for kw in ({"key": "enter"}, {"keys": ["down", "enter"]}, {"text": "/model opus", "enter": True}):
            assert actions.send_to_pane_by_id("fake-claude", **kw)["ok"] is False, kw
        assert pane.bytes == [], f"{pid}/{variant}: wrote {pane.bytes}"

    @pytest.mark.parametrize("footer", _FOOTERS)
    def test_any_shared_footer_under_a_stale_header_is_UNKNOWN(self, footer):
        for header, rt in (("  Select Model and Effort", "codex"),
                           ("  Select model\n  Switch between Claude models. Your pick…", "claude"),
                           ("╭─ ⚙ Model Picker — Select Provider ─────╮\n│ Current: X  │", "hermes"),
                           ("  Select a model  (type to search)\n  ↑↓ navigate · Enter select", "kimi")):
            screen = (f"{header}\n  Selected GPT-6.1-Sol\n\n  Enable experimental memory sync?\n"
                      f"  › 1. Yes, sync\n    2. No\n  {footer}")
            v = popups.detect(screen, rt)
            assert v.state == "unknown", (rt, footer, v.id)

    def test_the_audits_codex_reproduction(self, live_pane, monkeypatch):
        from conveyor_engine import preflight
        from observatory import actions
        v = popups.detect(CODEX_STALE_SHARED_FOOTER, "codex")
        assert v.state == "unknown" and preflight.awaiting_choice(CODEX_STALE_SHARED_FOOTER)
        pane = _funnel_pane(live_pane, monkeypatch, CODEX_STALE_SHARED_FOOTER, command="codex")
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.bytes == []

    @pytest.mark.parametrize("variant", sorted(_FOLLOW_UP))
    @pytest.mark.parametrize("pid", [c[0] for c in _PICKER_CUTS])
    def test_a_complete_picker_followed_by_a_newer_menu_is_UNKNOWN(self, pid, variant, live_pane,
                                                                   monkeypatch):
        from observatory import actions
        _pid, name, rt, _f, _t = next(c for c in _PICKER_CUTS if c[0] == pid)
        screen = "\n".join(_picker_lines(name) + _FOLLOW_UP[variant])
        v = popups.detect(screen, rt)
        assert v.state == "unknown", (pid, variant, v.id)
        pane = _funnel_pane(live_pane, monkeypatch, screen, command=rt)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.bytes == []

    @pytest.mark.parametrize("variant", sorted(_FOLLOW_UP))
    def test_a_newer_menu_between_the_hermes_picker_and_its_composer_is_UNKNOWN(self, variant):
        """Only a VERIFIED composer is excused after a picker — not every cursor line."""
        v = popups.detect(_hermes_update_with_follow_up(variant), "hermes")
        assert v.state == "unknown", (variant, v.id)

    def test_composers_are_verified_not_assumed(self):
        """A boxed menu's first row under its box edge is not a composer; grok's picker rows framed
        by plain rules are not. Claude's composer holding a TWO-line draft is AMBIGUOUS since audit
        rework #5 (a column-0 menu between plain rules looks the same): unknown, unless the sender
        typed exactly that text itself."""
        boxed = "\n".join(_FOLLOW_UP["boxed-untitled-footerless"])
        assert popups.detect(boxed, "claude").state == "unknown"
        draft = "\n".join(_BANNER + ["─" * 80, "❯ fix the bug", "  and run the tests", "─" * 80,
                                     "  ? for shortcuts"])
        v = popups.detect(draft, "claude")
        assert (v.state, v.draft) == ("unknown", "fix the bug\nand run the tests")
        assert not popups.has_composer(draft)
        assert popups.owns_draft(v, ["fix the bug and run the tests"])
        assert not popups.owns_draft(v, [])
        grok = (_FIX / "calibration" / "grok_effort_picker.txt").read_text(encoding="utf-8")
        assert not popups.has_composer(grok)
        assert popups.detect(grok, "grok").id == "grok-effort-picker"

    # ------------------------------------------------------------------------- long menus
    @pytest.mark.parametrize("kind", sorted(_LONG))
    def test_a_long_menu_is_UNKNOWN_and_its_question_is_quoted(self, kind):
        v = popups.detect(_LONG[kind], "claude")
        assert v.state == "unknown", kind
        assert "Choose a new storage policy?" in v.excerpt, v.excerpt
        assert popups.automated_send_refusal(v, keys=("Enter",))

    @pytest.mark.parametrize("kind", sorted(_LONG))
    def test_a_long_menu_is_never_a_clean_claude_prompt(self, kind):
        from conveyor_engine import preflight
        assert preflight.awaiting_choice(_LONG[kind])
        assert preflight.claude_clean_prompt(_LONG[kind]) is False

    @pytest.mark.parametrize("kind", sorted(_LONG))
    def test_a_long_menu_gets_zero_bytes_from_the_funnel_and_the_loop_engine(self, kind, live_pane,
                                                                             monkeypatch):
        from loop_engine import sender
        from observatory import actions
        pane = _funnel_pane(live_pane, monkeypatch, _LONG[kind])
        for kw in ({"key": "enter"}, {"keys": ["enter", "enter"]}, {"text": "1", "enter": True}):
            assert actions.send_to_pane_by_id("fake-claude", **kw)["ok"] is False, kw
        w = sender.send_word("fake-claude", "continue", ["continue"])
        k = sender.press_key("fake-claude", "enter")
        assert (w["reason"], k["reason"]) == ("popup_guard", "popup_guard")
        assert pane.bytes == [], f"{kind}: wrote {pane.bytes}"
        r = actions.send_to_pane_by_id("fake-claude", text="hi", source="sendbox")
        assert r["ok"] is True and pane.bytes, "a person's own input is never refused"

    @pytest.mark.parametrize("kind", sorted(_LONG))
    def test_a_long_menu_refuses_the_claude_preflight_with_no_key(self, kind, monkeypatch):
        from conveyor_engine import preflight
        from test_conveyor_preflight import FakeTransport
        monkeypatch.setattr(preflight, "_POLL_S", 0.0)
        monkeypatch.setattr(preflight, "_BOOT_MAX_S", 5.0)
        monkeypatch.setattr(preflight.time, "sleep", lambda *_a, **_k: None)
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": True, "live": 1, "max": 32})
        t = FakeTransport([_LONG[kind]])
        r = preflight.check_departure({"slug": "c", "loadout": {"CO": {"agent": "claude"}}},
                                      transport=t)
        assert not r.ok and r.state == "unknown_screen", r.line()
        assert t.keys_sent == [] and "Choose a new storage policy?" in r.line()

    @pytest.mark.parametrize("kind", sorted(_LONG))
    def test_a_long_menu_refuses_the_boot_gate_with_zero_bytes(self, kind, live_pane,
                                                              monkeypatch):
        from conveyor_engine import panes
        from observatory import holo_terminal
        pane, handle = live_pane("IDLE", popup_state="ASKING")
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: _LONG[kind])
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: _LONG[kind])
        with pytest.raises(panes.PopupRefused) as exc:
            _depart_co(handle)
        assert "Choose a new storage policy?" in exc.value.line()
        assert pane.bytes == []

    @pytest.mark.parametrize("screen", [LONG_MENU, LONG_UNNUMBERED, CODEX_STALE_SHARED_FOOTER,
                                        _hermes_update_with_follow_up("boxed-untitled-footerless")],
                             ids=["long-numbered", "long-unnumbered", "codex-stale-shared-footer",
                                  "hermes-picker-then-boxed-menu"])
    def test_mid_turn_it_is_a_HOLD(self, screen, env_loop):
        import train_store as ts
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        slug = "poplong"
        _write_card(ts, slug)
        rid = "2026-11-13_0907"
        _depart(env_loop, slug, rid)

        class _Drv(ScriptDriver):
            def screen(self, role):
                return screen if role == "CO" else ""

        class _Sensor:
            n = 0

            def is_done_with_turn(self, pane, now, *, settle_s=None):
                _Sensor.n += 1
                _poll_capped(_Sensor.n)
                return (True, "IDLE") if _Sensor.n == 1 else (False, "ASKING")

        eng = _engine(env_loop, slug, rid, _Drv(rid, {"CO": []}), sleep=lambda *_a: None)
        eng.sensor = _Sensor()
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "mid-turn" in text, (outcome, text)


# ================================================================== audit rework #5 regressions
@pytest.fixture(autouse=True)
def _clean_machine_typing():
    """The funnel's ownership record is per pane and process-wide: every test starts clean. (The
    lookup tolerates a funnel without the record, so a revert check measures behaviour, not an
    import error in every test.)"""
    from observatory import actions
    forget = getattr(actions, "forget_machine_typing", lambda *_a: None)
    forget()
    yield
    forget()


_RULE = "─" * 80
_CLAUDE_STATUS = ["  ⏵⏵ bypass permissions on (shift+tab to cycle) · ? for shortcuts"]
#: A fresh codex 0.147 pane above its input row (the committed typed capture's own lines): the
#: header box and the boot TIP, which sits in the input row's text column.
_CODEX_HEAD = (_FIX / "screens" / "composer" / "codex_composer_typed_300rows.txt").read_text(
    encoding="utf-8").splitlines()[:10]
_CODEX_STATUS = "  gpt-5.6-sol high · /home/user/project"
#: The audit's exact screen: an UNKNOWN unnumbered menu drawn in column 0 between two plain rules —
#: exactly where (and how) claude draws its input box.
AMBIG_MENU = "\n".join(_BANNER + ["Enable experimental memory sync?", _RULE, "❯ Yes, sync",
                                  "  Not this time", _RULE])


def _hermes_box(rows: list) -> str:
    """The committed hermes session screen with its input box holding ``rows``."""
    lines = (_FIX / "screens" / "hermes_session.txt").read_text(encoding="utf-8").splitlines()
    at = next(i for i, ln in enumerate(lines) if ln.rstrip() == "❯")
    return "\n".join(lines[:at] + rows + lines[at + 1:])


#: Every shape of "an input box holding several lines nobody here typed".
_AMBIG = {
    "audit": (AMBIG_MENU, "claude"),
    "with-claude-status": (AMBIG_MENU + "\n" + "\n".join(_CLAUDE_STATUS), "claude"),
    "nbsp-after-glyph": (AMBIG_MENU.replace("❯ Yes", "❯\xa0Yes"), "claude"),
    "three-rows": ("\n".join(_BANNER + ["Choose a sync mode", _RULE, "❯ Keep local", "  Sync now",
                                        "  Ask me later", _RULE] + _CLAUDE_STATUS), "claude"),
    "long-12-rows": ("\n".join(_BANNER + ["Choose a storage policy", _RULE, "❯ Policy 1"]
                               + [f"  Policy {i}" for i in range(2, 13)] + [_RULE]
                               + _CLAUDE_STATUS), "claude"),
    "a-persons-draft": ("\n".join(_BANNER + [_RULE, "❯ fix the bug", "  and run the tests", _RULE]
                                  + _CLAUDE_STATUS), "claude"),
    "hermes": (_hermes_box(["❯ Yes, sync", "  Not this time"]), "hermes"),
    "codex-over-its-status-line": ("\n".join(_CODEX_HEAD + ["› Yes, sync", "  Not this time", "",
                                                            _CODEX_STATUS]), "codex"),
}
_AMBIG_CLAUDE = sorted(k for k, (_s, rt) in _AMBIG.items() if rt == "claude")

_OC_DIALOG = (_FIX / "calibration" / "opencode_model_dialog.txt").read_text(encoding="utf-8")


def _in_tall_opencode_pane(dialog: str) -> str:
    """``dialog`` centred ~20 rows ABOVE the real composer box of a fresh 300-row opencode pane."""
    lines = (_FIX / "screens" / "composer" / "v2_opencode_composer_300rows_idle.txt").read_text(
        encoding="utf-8").splitlines()
    box = next(i for i, ln in enumerate(lines) if ln.strip().startswith("┃"))
    return "\n".join(lines[:box - 20] + [" " * 100 + d for d in dialog.splitlines()]
                     + lines[box - 20:])


#: OpenCode dialogs the catalogue does NOT know — ordinary CLI-update wording changes of the real
#: one, a brand-new list and a confirmation — all in its real frame (``Title … esc``).
_OC_UNKNOWN = {
    "audit-renamed": _OC_DIALOG.replace("Select model", "Choose model")
                               .replace("Connect provider", "Add provider"),
    "title-renamed": _OC_DIALOG.replace("Select model", "Pick a model"),
    "footer-renamed": _OC_DIALOG.replace("Connect provider", "Add provider"),
    "new-list": "Select agent                                      esc\nSearch\n\n"
                "● build\n  plan\n  general\n\nNew agent ctrl+n",
    "confirmation": "Delete this session?                              esc\n\n"
                    "This cannot be undone.\n\n   Cancel      Delete",
}
_OC_UNKNOWN["renamed-in-a-300-row-pane"] = _in_tall_opencode_pane(_OC_UNKNOWN["audit-renamed"])

#: Committed screens whose input box holds TYPED text (a probe's body, a half-typed word). Since
#: audit rework #6 text nobody here typed is not a ready input: unknown, with it as the draft.
_SCREENS_WITH_A_DRAFT = {
    "claude_headerless_code_wide_indent.txt": "Thi",
    "claude_composer_typed_300rows.txt": "PROBEHEAD alpha",
    "antigravity_composer_typed_300rows.txt": "PROBEHEAD alpha",
    "codex_composer_typed_300rows.txt": "PROBEHEAD alpha",
    "hermes_composer_typed_300rows.txt": "PROBEHEAD alpha",
}

_SCREEN_FIXTURES = sorted((_FIX / "screens").glob("*.txt")) + sorted(
    (_FIX / "screens" / "composer").glob("*.txt"))


def _runtime_of_fixture(path) -> str:
    return next((rt for rt in ("claude", "codex", "opencode", "hermes", "antigravity", "grok",
                               "kimi", "qwen") if rt in path.name), "")


class _BoxPane:
    """A pane whose input box WRAPS what is typed into it (40 columns), so long typing fills
    SEVERAL lines — the ambiguous shape. ``style``: claude's box between plain rules, or codex's
    input row above its status line (with the boot tip above it). C-u clears the box, Enter submits
    it (``swallow`` Enters are eaten first, the text staying in the box). ``lag``: the screen trails
    the newest write by that many characters."""

    def __init__(self, *, lag: int = 0, swallow: int = 0, style: str = "claude",
                 max_rows: int = 0):
        self.box, self.submitted, self.bytes = "", [], []
        self.lag, self.swallow, self.style, self.max_rows = lag, swallow, style, max_rows

    @property
    def screen(self) -> str:
        import textwrap
        shown = self.box[:max(0, len(self.box) - self.lag)]
        rows = textwrap.wrap(shown, 40) or [""]
        if self.max_rows:
            rows = rows[-self.max_rows:]          # a box that scrolls: only the draft's tail shows
        if self.style == "codex":
            glyph = "› "
            return "\n".join(_CODEX_HEAD + [f"› {s}" for s in self.submitted] + [""]
                             + [glyph + rows[0]] + ["  " + r for r in rows[1:]]
                             + ["", _CODEX_STATUS])
        return "\n".join(_BANNER + [f"> {s}" for s in self.submitted]
                         + ["", _RULE, "❯ " + rows[0]] + ["  " + r for r in rows[1:]]
                         + [_RULE] + _CLAUDE_STATUS)

    def write(self, data: bytes) -> None:
        self.bytes.append(data)
        if data == b"\x15":
            self.box = ""
        elif data == b"\r":
            if self.swallow:
                self.swallow -= 1
            else:
                self.submitted.append(self.box)
                self.box = ""
        elif not data.startswith(b"\x1b"):
            self.box += data.decode("utf-8")


@pytest.fixture
def box_pane(monkeypatch):
    """The REAL funnel and the REAL train ``_send_line`` over a :class:`_BoxPane`."""
    from conveyor_engine import panes
    from observatory import actions, holo_terminal

    def _install(pane, *, command: str = "claude"):
        def cap(_sid, lines=None, scrollback=None):
            return "\n".join(pane.screen.splitlines()[-lines:]) if lines else pane.screen
        monkeypatch.setattr(holo_terminal, "capture", cap)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda _sid, lines=None: cap(_sid, lines))
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "fake-claude", "command": command, "alive": True}])
        monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 40)
        monkeypatch.setattr(actions.ptyd_client, "input",
                            lambda _sid, data, **_kw: pane.write(data) or {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        return pane
    return _install


#: A long one-line body, as the train types a briefing (flattened, then sent in 400-char chunks).
_LONG_BODY = " ".join(f"Step {i}: read the card, run the tests and log the result." for i in range(20))


def _mid_turn(env_loop, screen: str, agent: str, rid: str, slug: str):
    import train_store as ts
    from test_conveyor_hold_resume import _engine
    from test_conveyor_loop import ScriptDriver, _depart, _write_card

    _write_card(ts, slug)
    _depart(env_loop, slug, rid)
    card = ts.read_card(slug)
    card["loadout"]["CO"] = {"agent": agent, "model": "auto", "effort": "auto"}
    ts._card_file(slug).write_text(json.dumps(card), encoding="utf-8")

    class _Drv(ScriptDriver):
        def screen(self, role):
            return screen if role == "CO" else ""

    class _Sensor:
        n = 0

        def is_done_with_turn(self, pane, now, *, settle_s=None):
            _Sensor.n += 1
            _poll_capped(_Sensor.n)
            return (True, "IDLE") if _Sensor.n == 1 else (False, "ASKING")

    eng = _engine(env_loop, slug, rid, _Drv(rid, {"CO": []}), sleep=lambda *_a: None)
    eng.sensor = _Sensor()
    return eng


class TestAuditRework5:
    """No blind keys, without exception: an input box holding SEVERAL lines may be an unknown menu
    drawn like one, so it fails CLOSED unless the machine typed exactly those lines itself; and an
    OpenCode dialog the catalogue does not know is unknown by its FRAME, whatever its words."""

    @pytest.fixture(autouse=True)
    def _second_look(self, monkeypatch):
        """The second look at the screen, as it still works once a line's own-typing window has
        passed (``actions._OWN_TYPING_WINDOW_S``). Inside the window the rest of the machine's
        line and its Enter go without it (TestLookOnceThenFinish)."""
        from observatory import actions
        monkeypatch.setattr(actions, "_OWN_TYPING_WINDOW_S", -1.0)

    # ------------------------------------------------- the ambiguous input box (P1, first finding)
    @pytest.mark.parametrize("kind", sorted(_AMBIG))
    def test_an_input_box_holding_several_lines_is_UNKNOWN(self, kind):
        from conveyor_engine import preflight
        screen, rt = _AMBIG[kind]
        v = popups.detect(screen, rt)
        assert v.state == "unknown" and v.draft.count("\n") >= 1, (kind, v)
        assert "input box" in v.describe()
        assert popups.automated_send_refusal(v, keys=("Enter",))
        assert popups.automated_send_refusal(v, text="/model opus")
        assert not popups.has_composer(screen)
        assert preflight.awaiting_choice(screen)
        assert preflight.claude_clean_prompt(screen) is False

    def test_the_audits_screen_is_quoted_with_its_question(self):
        v = popups.detect(AMBIG_MENU, "claude")
        assert (v.state, v.draft) == ("unknown", "Yes, sync\nNot this time")
        assert "Enable experimental memory sync?" in v.excerpt and "Not this time" in v.excerpt

    @pytest.mark.parametrize("kind", sorted(_AMBIG))
    def test_zero_bytes_from_the_funnel_and_the_loop_engine_and_a_person_still_types(
            self, kind, live_pane, monkeypatch):
        from loop_engine import sender
        from observatory import actions
        screen, rt = _AMBIG[kind]
        pane = _funnel_pane(live_pane, monkeypatch, screen, command=rt)
        for kw in ({"key": "enter"}, {"keys": ["down", "enter"]}, {"key": "ctrl-u"},
                   {"text": "/model opus", "enter": True}, {"text": "1"}):
            assert actions.send_to_pane_by_id("fake-claude", **kw)["ok"] is False, kw
        w = sender.send_word("fake-claude", "continue", ["continue"])
        k = sender.press_key("fake-claude", "enter")
        assert (w["reason"], k["reason"]) == ("popup_guard", "popup_guard")
        assert pane.bytes == [], f"{kind}: wrote {pane.bytes}"
        r = actions.send_to_pane_by_id("fake-claude", text="2", source="sendbox")
        assert r["ok"] is True and pane.bytes, "a person's own input is never refused"

    @pytest.mark.parametrize("kind", _AMBIG_CLAUDE)
    def test_the_claude_preflight_refuses_with_no_key(self, kind, monkeypatch):
        from conveyor_engine import preflight
        from test_conveyor_preflight import FakeTransport
        monkeypatch.setattr(preflight, "_POLL_S", 0.0)
        monkeypatch.setattr(preflight, "_BOOT_MAX_S", 5.0)
        monkeypatch.setattr(preflight.time, "sleep", lambda *_a, **_k: None)
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": True, "live": 1, "max": 32})
        t = FakeTransport([_AMBIG[kind][0]])
        r = preflight.check_departure({"slug": "c", "loadout": {"CO": {"agent": "claude"}}},
                                      transport=t)
        assert not r.ok and r.state == "unknown_screen", r.line()
        assert t.keys_sent == []

    @pytest.mark.parametrize("kind", _AMBIG_CLAUDE)
    def test_the_boot_gate_refuses_with_zero_bytes(self, kind, live_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import holo_terminal
        pane, handle = live_pane("IDLE", popup_state="ASKING")
        screen = _AMBIG[kind][0]
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: screen)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: screen)
        with pytest.raises(panes.PopupRefused) as exc:
            _depart_co(handle)
        assert "input box" in exc.value.line() or "does not recognise" in exc.value.line()
        assert pane.bytes == []

    @pytest.mark.parametrize("kind", ["audit", "long-12-rows", "hermes"])
    def test_mid_turn_it_is_a_HOLD(self, kind, env_loop):
        screen, rt = _AMBIG[kind]
        eng = _mid_turn(env_loop, screen, rt, "2026-11-14_0911", "popbox")
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "mid-turn" in text and "input box" in text, (outcome, text)

    @pytest.mark.parametrize("rows", [["❯"], ['❯\xa0Try "create a util logging.py that..."'],
                                      ["❯ Explain this error and how to fix it"],
                                      ["❯ Ask anything, or type / for commands…"]],
                             ids=["empty", "claude-boot-placeholder", "hermes-placeholder",
                                  "hermes-0.22.2-placeholder"])
    def test_a_box_holding_one_line_is_still_an_input_box(self, rows):
        from conveyor_engine import preflight
        claude = "\n".join(_BANNER + [_RULE] + rows + [_RULE] + _CLAUDE_STATUS)
        assert popups.detect(claude, "claude").state == "none"
        assert popups.has_composer(claude) and preflight.claude_clean_prompt(claude)
        assert popups.detect(_hermes_box(rows), "hermes").state == "none"

    @pytest.mark.parametrize("path", _SCREEN_FIXTURES, ids=lambda p: p.name)
    def test_no_committed_session_or_composer_screen_changes_reading(self, path):
        """Every real session screen and every real typed-composer capture stays NO pop-up — for
        its runtime and for an unnamed one (which also gets the dialog-frame rule). Since audit
        rework #6 a box holding typed text nobody here typed (a probe's body, a half-typed word)
        is the exception: unknown with that text as its draft — and owned once the machine's own
        record holds it."""
        screen = path.read_text(encoding="utf-8")
        for rt in (_runtime_of_fixture(path), ""):
            v = popups.detect(screen, rt)
            if path.name in _SCREENS_WITH_A_DRAFT:
                assert v.state == "unknown", (path.name, rt)
                assert v.draft.startswith(_SCREENS_WITH_A_DRAFT[path.name]), v.draft
                assert popups.owns_draft(v, [v.draft])
            else:
                assert v.state == "none", (path.name, rt)

    # ------------------------------------------------------------------------ ownership
    def test_the_trains_own_long_typing_is_OWNED_end_to_end(self, box_pane):
        """The REAL train line sender: C-u, the body in 400-char chunks (several calls), a check
        that it landed, then Enter as a SEPARATE call — over a box that wraps it onto many lines.
        Every write goes through; the body is submitted whole."""
        from conveyor_engine import panes
        pane = box_pane(_BoxPane())
        r = panes._send_line("fake-claude", _LONG_BODY, runtime="claude")
        assert r.get("ok") is True, r
        assert pane.submitted == [_LONG_BODY]
        assert pane.bytes[0] == b"\x15" and pane.bytes[-1] == b"\r"

    def test_a_long_body_whose_enter_is_eaten_gets_no_second_enter(self, box_pane):
        """Card 2026-11-28 (audit rework #1): an engine line gets ONE Enter. The long-body second
        Enter this test used to pin is gone; the text left in the box is reported NOT DELIVERED by
        the transport (tests/test_popup_guard_live_box.py), never pressed again."""
        from conveyor_engine import panes
        pane = box_pane(_BoxPane(swallow=1))        # the first Enter is eaten; the text stays
        r = panes._send_line("fake-claude", _LONG_BODY, runtime="claude")
        assert r.get("ok") is True and pane.submitted == [], (r, pane.submitted)
        assert pane.bytes.count(b"\r") == 1

    @pytest.mark.parametrize("body", ["BRIEFING go", _LONG_BODY], ids=["short", "long-wrapped"])
    def test_a_fresh_codex_pane_takes_the_trains_own_typing(self, body, box_pane):
        """Codex's input row is framed by its STATUS line, not rules; its boot tip sits in the same
        text column above it. Short typing is a one-line row; long typing wraps and is owned."""
        from conveyor_engine import panes
        pane = box_pane(_BoxPane(style="codex"), command="codex")
        r = panes._send_line("fake-claude", body, runtime="codex")
        assert r.get("ok") is True and pane.submitted == [body], (r, pane.submitted)

    def test_a_box_that_scrolls_a_long_body_still_shows_the_trains_own_typing(self, box_pane):
        """A CLI that caps its input box shows only the TAIL of a long body: owned when that tail
        is long (>= 200 characters) and reaches into the newest write."""
        from conveyor_engine import panes
        pane = box_pane(_BoxPane(max_rows=8))
        r = panes._send_line("fake-claude", _LONG_BODY, runtime="claude")
        assert r.get("ok") is True and pane.submitted == [_LONG_BODY], (r, pane.submitted)

    def test_one_call_text_and_enter_over_a_screen_that_lags_the_write(self, box_pane):
        from observatory import actions
        pane = box_pane(_BoxPane(lag=7))
        r = actions.send_to_pane_by_id("fake-claude", text=_LONG_BODY[:300], enter=True)
        assert r["ok"] is True, r
        assert pane.submitted == [_LONG_BODY[:300]]

    def test_a_persons_draft_is_never_owned(self, box_pane):
        from conveyor_engine import panes
        from observatory import actions
        pane = box_pane(_BoxPane())
        actions.send_to_pane_by_id("fake-claude", text=_LONG_BODY[:200], source="sendbox")
        before = list(pane.bytes)
        for kw in ({"key": "enter"}, {"key": "ctrl-u"}, {"text": "go", "enter": True}):
            assert actions.send_to_pane_by_id("fake-claude", **kw)["ok"] is False, kw
        assert panes._send_line("fake-claude", "BRIEFING", runtime="claude").get("ok") is not True
        assert pane.bytes == before and pane.submitted == [], "no machine byte after a person's draft"

    def test_a_person_adding_to_the_machines_text_makes_it_unowned(self, box_pane):
        from observatory import actions
        pane = box_pane(_BoxPane())
        assert actions.send_to_pane_by_id("fake-claude", text=_LONG_BODY[:120])["ok"] is True
        actions.send_to_pane_by_id("fake-claude", text=" and also delete the branch", source="sendbox")
        before = list(pane.bytes)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.bytes == before

    def test_a_menu_replacing_the_machines_typing_gets_no_enter(self, box_pane, monkeypatch):
        from observatory import actions, holo_terminal
        pane = box_pane(_BoxPane())
        assert actions.send_to_pane_by_id("fake-claude", text="/model opus")["ok"] is True
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: AMBIG_MENU)
        before = list(pane.bytes)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.bytes == before

    def test_ownership_is_the_machines_writes_from_a_write_boundary_into_the_last_write(self):
        v = popups.detect("\n".join(_BANNER + [_RULE, "❯ alpha bravo", "  charlie delta", _RULE]),
                          "claude")
        own = popups.owns_draft
        assert own(v, ["alpha bravo ", "charlie delta"])                  # the machine's two writes
        assert own(v, ["older text", "alpha bravo charlie delta echo"])   # the screen lags its tail
        assert not own(v, ["bravo charlie delta"])                        # a person typed "alpha"
        assert own(v, ["alpha bravo charlie delta", "echo foxtrot"])      # newest write not drawn yet
        assert not own(v, ["alpha bravo charlie delta", "echo", "foxtrot"])  # stale: 2 writes behind
        assert not own(v, ["xalpha bravo charlie delta"])                 # not at a boundary
        tail = "\n".join(f"line {i} of a long body the machine typed" for i in range(8))
        tv = popups.View(state="unknown", draft=tail)
        typed = ["intro " * 40 + tail.replace("\n", " ")]
        assert own(tv, typed)                       # a long scrolled tail of the newest write
        assert own(tv, typed + ["a newer write"])               # the newest not drawn yet
        assert not own(tv, typed + ["a newer write", "and one more"])   # two writes behind: stale
        short = popups.View(state="unknown", draft="Yes, sync\nNot this time")
        assert not own(short, ["please answer yes, sync not this time"])  # short: boundary only
        assert not own(popups.detect(AMBIG_MENU, "claude"), ["/model opus"])
        assert not own(popups.View(state="unknown", excerpt="x"), ["x"])  # only a draft is ownable

    def test_the_loop_excuses_only_the_trains_own_box(self, env_loop):
        from observatory import actions
        screen = "\n".join(_BANNER + [_RULE, "❯ alpha bravo", "  charlie delta", _RULE])
        eng = _mid_turn(env_loop, screen, "claude", "2026-11-14_0912", "popown")
        assert eng._blocking_popup("CO").draft == "alpha bravo\ncharlie delta"
        actions._note_machine_write("pane:CO", b"alpha bravo charlie delta",
                                    b"alpha bravo charlie delta",
                                    screen="\n".join(_BANNER + [_RULE, "❯", _RULE]))
        assert eng._blocking_popup("CO") is None

    # ------------------------------------------------ OpenCode dialogs (P1, second finding)
    @pytest.mark.parametrize("kind", sorted(_OC_UNKNOWN))
    def test_an_opencode_dialog_the_catalogue_does_not_know_is_UNKNOWN(self, kind):
        screen = _OC_UNKNOWN[kind]
        for rt in ("opencode", ""):
            v = popups.detect(screen, rt)
            assert v.state == "unknown", (kind, rt, v.id)
            assert popups.automated_send_refusal(v, keys=("Enter",))
        from conveyor_engine import preflight
        assert preflight.awaiting_choice(screen)

    def test_the_real_opencode_dialog_is_still_the_catalogued_one(self):
        assert popups.detect(_OC_DIALOG, "opencode").id == "opencode-model-dialog"
        tall = _in_tall_opencode_pane(_OC_DIALOG)
        assert popups.detect(tall, "opencode").id == "opencode-model-dialog"

    @pytest.mark.parametrize("kind", sorted(_OC_UNKNOWN))
    def test_an_unknown_opencode_dialog_gets_zero_bytes_and_a_person_still_types(
            self, kind, live_pane, monkeypatch):
        from loop_engine import sender
        from observatory import actions
        pane = _funnel_pane(live_pane, monkeypatch, _OC_UNKNOWN[kind], command="opencode")
        for kw in ({"key": "enter"}, {"keys": ["down", "enter"]}, {"key": "escape"},
                   {"text": "/model opus", "enter": True}):
            assert actions.send_to_pane_by_id("fake-claude", **kw)["ok"] is False, kw
        w = sender.send_word("fake-claude", "continue", ["continue"])
        k = sender.press_key("fake-claude", "enter")
        assert (w["reason"], k["reason"]) == ("popup_guard", "popup_guard")
        assert pane.bytes == [], f"{kind}: wrote {pane.bytes}"
        r = actions.send_to_pane_by_id("fake-claude", key="enter", source="sendbox")
        assert r["ok"] is True and pane.bytes, "a person's own input is never refused"

    @pytest.mark.parametrize("kind", ["audit-renamed", "renamed-in-a-300-row-pane", "confirmation"])
    def test_an_unknown_opencode_dialog_refuses_the_boot_gate_with_zero_bytes(
            self, kind, live_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import holo_terminal
        pane, _h = live_pane("IDLE")
        screen = _OC_UNKNOWN[kind]
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": "fake-claude", "command": "opencode", "alive": True}])
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: screen)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: screen)
        handle = panes.PaneHandle(role="CO", runtime="opencode", session_id="fake-claude", cwd="/w")
        card = {"slug": "pop", "loadout": {"CO": {"agent": "opencode", "model": "minimax-m3",
                                                  "effort": "auto"}}}
        with pytest.raises(panes.PopupRefused):
            panes.spawn_and_brief_role(
                "CO", card, {"run_id": "r", "workspace": "/w"}, panes.LiveTransport(),
                cfg={"agents": {"opencode": {"setup_template": ["/model {model}"]}}},
                handle=handle, briefing_for=lambda *_a: "BRIEFING")
        assert pane.bytes == []

    @pytest.mark.parametrize("kind", ["audit-renamed", "renamed-in-a-300-row-pane"])
    def test_an_unknown_opencode_dialog_mid_turn_is_a_HOLD(self, kind, env_loop):
        eng = _mid_turn(env_loop, _OC_UNKNOWN[kind], "opencode", "2026-11-14_0913", "popoc")
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "mid-turn" in text and "esc" in text, (outcome, text)


# ================================================================== audit rework #6 regressions
#: The audit's exact ONE-option screen: an unknown chooser with a single row, drawn in column 0
#: between two plain rules — where claude draws its input box.
ONE_OPTION = "\n".join(_BANNER + ["Enable experimental memory sync?", _RULE, "❯ Yes, sync", _RULE])
_ONE = {
    "audit": (ONE_OPTION, "claude"),
    "with-claude-status": (ONE_OPTION + "\n" + "\n".join(_CLAUDE_STATUS), "claude"),
    "nbsp-after-glyph": (ONE_OPTION.replace("❯ Yes", "❯\xa0Yes"), "claude"),
    "a-persons-one-line-draft": ("\n".join(_BANNER + [_RULE, "❯ also delete the branch", _RULE]
                                           + _CLAUDE_STATUS), "claude"),
    "hermes": (_hermes_box(["❯ Yes, sync"]), "hermes"),
    "codex-above-its-status-line": ("\n".join(_CODEX_HEAD + ["› Yes, sync", "", _CODEX_STATUS]),
                                    "codex"),
    "antigravity-frame": ("\n".join([_RULE, "> Yes, sync", _RULE]), "antigravity"),
}
_ONE_CLAUDE = sorted(k for k, (_s, rt) in _ONE.items() if rt == "claude")

#: Every placeholder the catalogue holds, as the CLIs draw them (claude's from its 2.1.322 binary,
#: with ``<filepath>`` and with a repository file; codex's and hermes' from real captures).
_CLAUDE_EXAMPLES = ["fix lint errors", "fix typecheck errors", "how does {f} work?", "refactor {f}",
                    "how do I log an error?", "edit {f} to...", "write a test for {f}",
                    "create a util logging.py that..."]
_PLACEHOLDER_LINES = (
    [f'Try "{e.format(f=f)}"' for e in _CLAUDE_EXAMPLES for f in ("<filepath>", "src/app/main.py")]
    + ["Press up to edit queued messages", "Press up to edit queued messages, Enter to send them "
       "immediately", "Press up to select a queued message, then Enter to edit it",
       "Press up to select a queued message to edit, or Enter to send them now",
       "Press Enter to edit the selected message, or up again for history",
       "Press Enter to edit the selected message, or up again for an older one",
       "Message @reviewer…", "Ask Codex to do anything", "Explain this codebase",
       "Explain this error and how to fix it", "Ask anything, or type / for commands…"])
#: antigravity 1.5.11's agent-mode hints (live 2026-11-18), one per shift+tab mode — agy's ONLY
#: when the runtime is known (audit 2026-11-18 #5), so they are tested in agy's own box.
_AGY_MODE_HINTS = ("Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
                   "Plan mode: research & plan only (shift+tab to cycle)",
                   "Accept-edits mode: file edits auto-approved (shift+tab to cycle)")


class _RecordedInput:
    """ptyd's input endpoint, scripted: each call returns the next result (a dict, or an exception
    to raise) and records what it was given; a result's ``written`` bytes land in the pane."""

    def __init__(self, pane, results):
        self.pane, self.results, self.calls = pane, list(results), []

    def __call__(self, _sid, data, **_kw):
        self.calls.append(data)
        res = self.results.pop(0) if self.results else {"ok": True}
        if isinstance(res, BaseException):
            raise res
        n = res.get("written")
        landed = data if n is None and res.get("ok") else data[:n or 0]
        if landed:
            self.pane.write(landed)
        return res


class TestAuditRework6:
    """Ownership comes only from bytes ptyd actually took; and an input box holding ONE line is a
    ready input only when that line is a catalogued placeholder (or the machine's own typing) — a
    one-option unknown menu drawn like an input box fails closed like any other."""

    # --------------------------------------- ownership from COMMITTED bytes (first finding)
    def test_a_write_that_ptyd_refused_never_owns_the_box(self, box_pane, monkeypatch):
        """The audit's sequence: a text write ptyd refused (ok=False, written=0), then an unknown
        box holding exactly that text — the next automated Enter gets NOTHING."""
        from observatory import actions, holo_terminal
        pane = box_pane(_BoxPane())
        inp = _RecordedInput(pane, [{"ok": False, "written": 0}])
        monkeypatch.setattr(actions.ptyd_client, "input", inp)
        r = actions.send_to_pane_by_id("fake-claude", text="Yes, sync Not this time")
        assert r["ok"] is False and pane.bytes == []
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: AMBIG_MENU)
        v = popups.detect(AMBIG_MENU, "claude")
        assert not actions.owns_draft("fake-claude", v)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.bytes == [] and b"\r" not in inp.calls

    def test_a_partial_write_owns_only_what_landed(self, box_pane, monkeypatch):
        from observatory import actions
        pane = box_pane(_BoxPane())
        monkeypatch.setattr(actions.ptyd_client, "input",
                            _RecordedInput(pane, [{"ok": False, "written": 4}]))
        actions.send_to_pane_by_id("fake-claude", text="Yes, sync Not this time")
        assert pane.box == "Yes,"
        assert actions.owns_draft("fake-claude", popups.View(state="unknown", draft="Yes,"),
                                  pane.screen)
        assert not actions.owns_draft("fake-claude", popups.View(
            state="unknown", draft="Yes, sync\nNot this time"), pane.screen)

    def test_a_write_that_raises_records_nothing(self, box_pane, monkeypatch):
        from observatory import actions
        box_pane(_BoxPane())
        monkeypatch.setattr(actions.ptyd_client, "input",
                            _RecordedInput(_BoxPane(), [RuntimeError("ptyd went away")]))
        with pytest.raises(RuntimeError):
            actions.send_to_pane_by_id("fake-claude", text="Yes, sync")
        assert not actions.owns_draft("fake-claude", popups.View(state="unknown", draft="Yes, sync"))

    def test_only_a_ctrl_u_that_landed_clears_the_record(self, box_pane, monkeypatch):
        from observatory import actions
        pane = box_pane(_BoxPane())
        mine = popups.View(state="unknown", draft="alpha bravo")
        assert actions.send_to_pane_by_id("fake-claude", text="alpha bravo")["ok"] is True
        monkeypatch.setattr(actions.ptyd_client, "input",
                            _RecordedInput(pane, [{"ok": False, "written": 0}]))
        actions.send_to_pane_by_id("fake-claude", key="ctrl-u")       # did NOT clear the line…
        assert pane.box == "alpha bravo"
        assert actions.owns_draft("fake-claude", mine, pane.screen)                 # …still mine
        monkeypatch.setattr(actions.ptyd_client, "input", _RecordedInput(pane, [{"ok": True}]))
        assert actions.send_to_pane_by_id("fake-claude", key="ctrl-u")["ok"] is True
        assert not actions.owns_draft("fake-claude", mine, pane.screen)  # cleared: nothing owned

    def test_concurrent_failed_writes_never_enter_the_record(self, box_pane, monkeypatch):
        import threading
        from observatory import actions
        box_pane(_BoxPane())

        def inp(_sid, data, **_kw):
            return {"ok": False, "written": 0} if data.startswith(b"B") else {"ok": True}
        monkeypatch.setattr(actions.ptyd_client, "input", inp)
        threads = [threading.Thread(target=actions.send_to_pane_by_id, args=("fake-claude",),
                                    kwargs={"text": f"{c}{i}"})
                   for i in range(8) for c in "AB"]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        writes = (actions._machine_typed.get("fake-claude") or {}).get("writes", [])
        assert writes and all(w.startswith("A") for w in writes), writes

    # --------------------------------- the ONE-option menu drawn like a box (second finding)
    @pytest.mark.parametrize("kind", sorted(_ONE))
    def test_an_input_box_holding_one_unaccounted_line_is_UNKNOWN(self, kind):
        from conveyor_engine import preflight
        screen, rt = _ONE[kind]
        for runtime in (rt, ""):
            v = popups.detect(screen, runtime)
            assert v.state == "unknown" and v.draft and "\n" not in v.draft, (kind, runtime, v)
            assert popups.automated_send_refusal(v, keys=("Enter",))
        assert not popups.has_composer(screen)
        assert preflight.awaiting_choice(screen)
        assert preflight.claude_clean_prompt(screen) is False

    def test_the_audits_screen_is_quoted(self):
        v = popups.detect(ONE_OPTION, "claude")
        assert (v.state, v.draft) == ("unknown", "Yes, sync")
        assert "Enable experimental memory sync?" in v.excerpt and "input box" in v.describe()

    @pytest.mark.parametrize("kind", sorted(_ONE))
    def test_zero_bytes_from_the_funnel_and_the_loop_engine_and_a_person_still_types(
            self, kind, live_pane, monkeypatch):
        from loop_engine import sender
        from observatory import actions
        screen, rt = _ONE[kind]
        pane = _funnel_pane(live_pane, monkeypatch, screen, command=rt)
        for kw in ({"key": "enter"}, {"keys": ["down", "enter"]}, {"key": "ctrl-u"},
                   {"text": "/model opus", "enter": True}, {"text": "1"}):
            assert actions.send_to_pane_by_id("fake-claude", **kw)["ok"] is False, kw
        w = sender.send_word("fake-claude", "continue", ["continue"])
        k = sender.press_key("fake-claude", "enter")
        assert (w["reason"], k["reason"]) == ("popup_guard", "popup_guard")
        assert pane.bytes == [], f"{kind}: wrote {pane.bytes}"
        r = actions.send_to_pane_by_id("fake-claude", key="enter", source="sendbox")
        assert r["ok"] is True and pane.bytes, "a person's own input is never refused"

    @pytest.mark.parametrize("kind", _ONE_CLAUDE)
    def test_the_claude_preflight_refuses_with_no_key(self, kind, monkeypatch):
        from conveyor_engine import preflight
        from test_conveyor_preflight import FakeTransport
        monkeypatch.setattr(preflight, "_POLL_S", 0.0)
        monkeypatch.setattr(preflight, "_BOOT_MAX_S", 5.0)
        monkeypatch.setattr(preflight.time, "sleep", lambda *_a, **_k: None)
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": True, "live": 1, "max": 32})
        t = FakeTransport([_ONE[kind][0]])
        r = preflight.check_departure({"slug": "c", "loadout": {"CO": {"agent": "claude"}}},
                                      transport=t)
        assert not r.ok and r.state == "unknown_screen", r.line()
        assert t.keys_sent == []

    @pytest.mark.parametrize("kind", _ONE_CLAUDE)
    def test_the_boot_gate_refuses_with_zero_bytes(self, kind, live_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import holo_terminal
        pane, handle = live_pane("IDLE", popup_state="ASKING")
        screen = _ONE[kind][0]
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: screen)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: screen)
        with pytest.raises(panes.PopupRefused):
            _depart_co(handle)
        assert pane.bytes == []

    @pytest.mark.parametrize("kind", ["audit", "hermes", "codex-above-its-status-line"])
    def test_mid_turn_it_is_a_HOLD(self, kind, env_loop):
        screen, rt = _ONE[kind]
        eng = _mid_turn(env_loop, screen, rt, "2026-11-14_0921", "popone")
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "mid-turn" in text and "input box" in text, (outcome, text)

    # ------------------------------------------------------------------- the controls
    @pytest.mark.parametrize("line", _PLACEHOLDER_LINES)
    def test_every_catalogued_placeholder_is_a_ready_input(self, line):
        from conveyor_engine import preflight
        assert popups.is_placeholder(line)
        claude = "\n".join(_BANNER + [_RULE, "❯\xa0" + line, _RULE] + _CLAUDE_STATUS)
        assert popups.detect(claude, "claude").state == "none"
        assert popups.has_composer(claude) and preflight.claude_clean_prompt(claude)
        codex = "\n".join(_CODEX_HEAD + ["› " + line, "", _CODEX_STATUS])
        assert popups.detect(codex, "codex").state == "none"

    def test_the_real_boot_screens_are_ready_inputs(self):
        """The live claude 2.1.322 and codex 0.167.2 boot screens of this card's real pre-flight
        (paths neutralised), and the committed codex 0.144.4 capture."""
        from conveyor_engine import preflight
        claude = "\n".join(_BANNER + [_RULE, '❯ Try "how do I log an error?"', _RULE,
                                      "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"])
        assert popups.detect(claude, "claude").state == "none"
        assert preflight.claude_clean_prompt(claude)
        codex = "› Ask Codex to do anything\n\n  GPT-6.1-Sol default · /home/user/project\n" \
                "  ← for agents · ? for shortcuts"
        assert popups.detect(codex, "codex").state == "none"
        committed = (_FIX / "preflight" / "codex_clean_prompt_screen.txt").read_text(encoding="utf-8")
        assert popups.detect(committed, "codex").state == "none"

    @pytest.mark.parametrize("line", ['Try "delete the repository"', "Ask Codex anything",
                                      "Explain this codebase please", "Try how do I log an error?"])
    def test_a_near_miss_of_a_placeholder_is_not_one(self, line):
        assert not popups.is_placeholder(line)
        claude = "\n".join(_BANNER + [_RULE, "❯ " + line, _RULE])
        assert popups.detect(claude, "claude").state == "unknown"

    def test_the_trains_own_one_line_typing_is_owned_and_submitted(self, box_pane):
        from conveyor_engine import panes
        pane = box_pane(_BoxPane())
        for line in ("/model opus", "/effort high"):
            assert panes._send_line("fake-claude", line, runtime="claude").get("ok") is True
        assert pane.submitted == ["/model opus", "/effort high"]

    def test_machine_driven_claude_panes_boot_without_prompt_suggestions(self, monkeypatch):
        """The input-state evidence: the train's claude panes get claude's own switch, at THIS
        spawn only — the env with no extra is still exactly ``_agent_env()`` (HA-T-S-B)."""
        from conveyor_engine import panes
        from observatory import actions, config
        seen = []
        monkeypatch.setattr(actions.ptyd_client, "spawn",
                            lambda argv, cwd, env=None, **_k: seen.append(env) or {"id": "s1"})
        assert config.automated_pane_env("claude") == {"CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "false"}
        assert config.automated_pane_env("codex") == {}
        h = panes.LiveTransport().spawn(role="CO", runtime="claude", cwd="/w")
        assert h is not None and seen[-1]["CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"] == "false"
        assert {k: v for k, v in seen[-1].items() if k != "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"} \
            == {k: v for k, v in actions._agent_env().items()
                if k != "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"}
        panes.LiveTransport().spawn(role="CO", runtime="codex", cwd="/w")
        assert seen[-1] == actions._agent_env()
        actions.spawn_crew_agent("claude", "/w")
        assert seen[-1] == actions._agent_env()

    def test_crew_claude_panes_get_the_same_switch(self, monkeypatch):
        from crew import service
        from observatory import actions
        got = {}
        monkeypatch.setattr(actions, "spawn_crew_agent",
                            lambda rt, cwd=None, **kw: got.update(rt=rt, **kw) or {"ok": True})
        plan = {"runtime": "claude", "cwd": "/w", "sandbox": False}
        service.CrewRegistry._spawn_role(object(), "c1", "CO", plan)   # unjailed: no registry state
        assert got == {"rt": "claude", "extra_env": {"CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "false"}}
        got.clear()
        service.CrewRegistry._spawn_role(object(), "c1", "CO", dict(plan, runtime="codex"))
        # no prompt-suggestion switch for codex — only its own pane-local update-check-off flag
        # (crew/runtime_args.py: codex 0.169.0 drew its update menu over a crew agent that was
        # already called ready; tests/test_crew_codex_0169_onboarding.py)
        assert got == {"rt": "codex", "extra_args": ["-c", "check_for_update_on_startup=false"]}


# ================================================================== audit rework #7 regressions
#: The audit's screen: after the machine SUBMITTED "continue", an unknown one-option menu whose only
#: row reads "continue", drawn like claude's input box.
ONE_CONTINUE = "\n".join(_BANNER + ["Enable experimental memory sync?", _RULE, "❯ continue", _RULE])
_EMPTY_CLAUDE_BOX = "\n".join(_BANNER + [_RULE, "❯", _RULE] + _CLAUDE_STATUS)


def _record(pid: str):
    from observatory import actions
    return actions._machine_typed.get(pid)


class TestAuditRework7:
    """Ownership lives for ONE pending input generation: a submitted word, a box seen ready, any
    other key and any input that is not the machine's all end it — a later unknown menu whose row
    repeats the old word owns nothing. A long body's swallowed-Enter retry is still the machine's."""

    @pytest.mark.parametrize("observed", [True, False], ids=["seen-empty-between", "never-seen"])
    def test_a_submitted_word_never_owns_a_later_menu_through_the_funnel(
            self, observed, box_pane, monkeypatch):
        from conveyor_engine import panes
        from loop_engine import sender
        from observatory import actions, holo_terminal
        pane = box_pane(_BoxPane())
        r = actions.send_to_pane_by_id("fake-claude", text="continue", enter=True)
        assert r["ok"] is True and pane.submitted == ["continue"]
        if observed:                                   # the suite reads the empty box (a gate)
            assert panes._gate_view("fake-claude", pane.screen, "claude").state == "none"
            assert _record("fake-claude") is None
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: ONE_CONTINUE)
        v = popups.detect(ONE_CONTINUE, "claude")
        assert (v.state, v.draft) == ("unknown", "continue")
        assert not actions.owns_draft("fake-claude", v)
        before = list(pane.bytes)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert sender.press_key("fake-claude", "enter")["reason"] == "popup_guard"
        assert sender.send_word("fake-claude", "continue", ["continue"])["reason"] == "popup_guard"
        assert pane.bytes == before, "a byte reached the unknown menu"

    def test_the_send_gate_and_the_boot_gate_refuse_the_menu_after_a_submitted_word(
            self, live_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import actions, holo_terminal
        pane, handle = live_pane("IDLE")
        assert actions.send_to_pane_by_id("fake-claude", text="continue", enter=True)["ok"] is True
        monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_k: ONE_CONTINUE)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: ONE_CONTINUE)
        before = list(pane.bytes)
        t = panes.LiveTransport()
        blocking = t.clear_popups(handle)                          # THE SEND GATE
        assert blocking is not None and blocking.draft == "continue"
        r = t.send(handle, "continue", kind="nudge")
        assert r.get("ok") is False and r.get("popup"), r
        assert t.wait_ready(handle, timeout=0.2) is False          # THE BOOT GATE
        assert t.popup_blocked(handle) is not None
        assert pane.bytes == before

    def test_mid_turn_it_is_a_HOLD_after_the_turn_word_was_submitted(self, env_loop):
        from observatory import actions
        eng = _mid_turn(env_loop, ONE_CONTINUE, "claude", "2026-11-14_0931", "popcont")
        actions._note_machine_write("pane:CO", b"continue", b"continue")
        actions._note_machine_write("pane:CO", b"\r", b"\r")       # submitted
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "mid-turn" in text and "input box" in text, (outcome, text)

    def test_a_short_word_is_never_owned_after_its_enter_landed(self):
        from observatory import actions
        v = popups.View(state="unknown", draft="continue")
        actions._note_machine_write("p", b"continue", b"continue", screen=_EMPTY_CLAUDE_BOX)
        assert actions.owns_draft("p", v, _claude_box("continue"))  # pending: the machine's own
        actions._note_machine_write("p", b"\r", b"\r")
        assert not actions.owns_draft("p", v, _claude_box("continue"))   # submitted: no longer
        actions._note_machine_write("p", b"\r", b"")               # an Enter that never landed…
        actions._note_machine_write("q", b"go on", b"go on", screen=_EMPTY_CLAUDE_BOX)
        actions._note_machine_write("q", b"\r", b"")               # …does not submit
        assert actions.owns_draft("q", popups.View(state="unknown", draft="go on"),
                                  _claude_box("go on"))

    def test_a_long_bodys_swallowed_enter_is_left_owned_and_never_retried(self, box_pane):
        """A long body whose Enter is eaten: ONE Enter (card 2026-11-28 — the second one is gone);
        the text stays in the box, and on that unchanged screen it is still the machine's own (a
        person's send or a later card may finish it; nothing here presses again)."""
        from conveyor_engine import panes
        from observatory import actions
        pane = box_pane(_BoxPane(swallow=1))
        assert panes._send_line("fake-claude", _LONG_BODY, runtime="claude").get("ok") is True
        assert pane.submitted == [] and pane.bytes.count(b"\r") == 1
        v = popups.detect(pane.screen, "claude")
        assert actions.owns_draft("fake-claude", v, pane.screen)

    def test_a_ready_box_seen_after_the_screen_had_time_ends_a_pending_generation(self, monkeypatch):
        from observatory import actions
        v = popups.View(state="unknown", draft="continue")
        typed = _claude_box("continue")
        actions._note_machine_write("p", b"continue", b"continue", screen=_EMPTY_CLAUDE_BOX)
        actions.note_input_seen("p", _EMPTY_CLAUDE_BOX)            # at once: the screen may lag
        assert actions.owns_draft("p", v, typed)
        clock = actions.time.monotonic() + actions._SEEN_READY_AFTER_S + 0.1
        monkeypatch.setattr(actions.time, "monotonic", lambda: clock)
        actions.note_input_seen("p", ONE_CONTINUE)                 # not a ready box: no change
        assert actions.owns_draft("p", v, typed)
        actions.note_input_seen("p", _EMPTY_CLAUDE_BOX)            # later: the CLI's real state
        assert not actions.owns_draft("p", v, typed) and _record("p") is None

    def test_a_placeholder_box_counts_as_ready(self):
        from observatory import actions
        actions._note_machine_write("p", b"continue", b"continue")
        actions._note_machine_write("p", b"\r", b"\r")
        actions.note_input_seen("p", "\n".join(_BANNER + [_RULE, '❯ Try "fix lint errors"', _RULE]))
        assert _record("p") is None

    @pytest.mark.parametrize("key", [b"\x1b[B", b"\x1b[A", b"\x1b", b"\t", b"\x15"],
                             ids=["down", "up", "escape", "tab", "ctrl-u"])
    def test_any_other_landed_key_ends_the_generation(self, key):
        from observatory import actions
        actions._note_machine_write("p", b"continue", b"continue")
        actions._note_machine_write("p", key, b"")                 # did not land: no change
        assert _record("p") is not None
        actions._note_machine_write("p", key, key)
        assert _record("p") is None

    def test_a_persons_input_ends_the_generation(self, box_pane):
        from observatory import actions
        pane = box_pane(_BoxPane())
        assert actions.send_to_pane_by_id("fake-claude", text="continue")["ok"] is True
        assert _record("fake-claude") is not None
        actions.send_to_pane_by_id("fake-claude", text=" now", source="sendbox")
        assert _record("fake-claude") is None
        before = list(pane.bytes)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.bytes == before

    def test_a_terminal_keystroke_ends_the_generation_too(self):
        """The relay (``api/ws.py``) forwards a person's keystrokes straight to ptyd; it drops the
        machine's ownership of the pane as it mirrors them (wiring check — the socket itself is
        not driven here)."""
        import inspect

        from api import ws
        src = inspect.getsource(ws)
        mirror = src.index("line_mirror.feed(sid, typed, line_mirror.DIRECT)")
        assert "actions.forget_machine_typing(sid)" in src[mirror:mirror + 400]


# ================================================================== audit rework #8 regressions
#: The audit's long body: it STARTS with "continue" (388+ characters in all).
BODY_CONTINUE = "continue " + " ".join(
    ["implement the next step of the card, run the whole test suite and log the result."] * 4)
#: What a CLI may draw the instant it CONSUMES that body — no empty frame in between: (a) an unknown
#: one-option menu whose row is the body's first word; (b) a new confirmation QUOTING the body.
_RESEND_CONFIRM = "\n".join(_BANNER + ["Resend this message to the cloud?", _RULE]
                            + ["❯ " + BODY_CONTINUE[:150], "  " + BODY_CONTINUE[150:300],
                               "  " + BODY_CONTINUE[300:]] + [_RULE])
_AFTER_SUBMIT = {"short-prefix-menu": ONE_CONTINUE, "full-copy-confirmation": _RESEND_CONFIRM}


class _ConsumingPane(_BoxPane):
    """A box pane that, the moment an Enter submits its text, draws ``next_screen`` instead."""

    def __init__(self, next_screen: str, **kw):
        super().__init__(**kw)
        self.next_screen = next_screen

    @property
    def screen(self) -> str:
        return self.next_screen if self.submitted else super().screen


def _submit_through_the_funnel(kind: str, how: str):
    """Type BODY_CONTINUE and press Enter through the REAL funnel: in one chunk, or (the audit's
    second form) as a long chunk followed by a SHORT final write."""
    from observatory import actions
    if how == "short-final-write":
        assert actions.send_to_pane_by_id("fake-claude", text=BODY_CONTINUE[9:] + " ")["ok"]
        assert actions.send_to_pane_by_id("fake-claude", text="continue")["ok"]
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"]
    else:
        assert actions.send_to_pane_by_id("fake-claude", text=BODY_CONTINUE, enter=True)["ok"]


class TestAuditRework8:
    """A submitted body's retry is owned ONLY in the unchanged context it was submitted in: a new
    menu or confirmation drawn on the Enter — a short row that repeats its first word, or a full
    copy of it under a new title — owns nothing, whatever the body's length."""

    @pytest.mark.parametrize("how", ["one-write", "short-final-write"])
    @pytest.mark.parametrize("kind", sorted(_AFTER_SUBMIT))
    def test_what_is_drawn_on_the_enter_is_never_owned_through_the_funnel(
            self, kind, how, box_pane):
        from conveyor_engine import panes
        from loop_engine import sender
        from observatory import actions
        pane = box_pane(_ConsumingPane(_AFTER_SUBMIT[kind]))
        _submit_through_the_funnel(kind, how)
        assert len(pane.submitted) == 1
        screen = pane.screen
        v = popups.detect(screen, "claude")
        assert v.state == "unknown" and v.draft, v
        assert not actions.owns_draft("fake-claude", v, screen)
        assert panes._gate_view("fake-claude", screen, "claude").state == "unknown"
        before = list(pane.bytes)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert sender.press_key("fake-claude", "enter")["reason"] == "popup_guard"
        assert pane.bytes == before, "a CR reached the new menu"

    @pytest.mark.parametrize("kind", sorted(_AFTER_SUBMIT))
    def test_the_trains_own_line_sender_sends_no_second_enter_into_it(self, kind, box_pane,
                                                                       monkeypatch):
        """``type_line`` (the real `_send_line`) presses a second Enter for a long body whose tail
        is still on screen — the full-copy confirmation shows that tail, so the second Enter IS
        attempted there, and must be refused; the short-prefix menu does not show it."""
        from conveyor_engine import panes
        from observatory import actions
        pane = box_pane(_ConsumingPane(_AFTER_SUBMIT[kind]))
        real, enters = actions.send_to_pane_by_id, []

        def spy(pid, **kw):
            r = real(pid, **kw)
            if kw.get("key") == "enter":
                enters.append(r.get("ok"))
            return r
        monkeypatch.setattr(actions, "send_to_pane_by_id", spy)
        panes._send_line("fake-claude", BODY_CONTINUE, runtime="claude")
        assert pane.submitted == [BODY_CONTINUE]
        assert pane.bytes.count(b"\r") == 1, "the second Enter reached the new screen"
        # card 2026-11-28: no second Enter is even attempted any more, on either screen
        assert enters == [True], enters

    @pytest.mark.parametrize("kind", sorted(_AFTER_SUBMIT))
    def test_the_send_gate_and_the_boot_gate_refuse_it(self, kind, box_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import holo_terminal
        pane = box_pane(_ConsumingPane(_AFTER_SUBMIT[kind]))
        _submit_through_the_funnel(kind, "one-write")

        class _PS:
            def update(self, _sid, _t):
                return "IDLE"

            def state_since(self, _sid):
                return 0.0
        monkeypatch.setattr(holo_terminal, "PaneState", _PS)
        handle = panes.PaneHandle(role="CO", runtime="claude", session_id="fake-claude", cwd="/w")
        t = panes.LiveTransport()
        before = list(pane.bytes)
        assert t.clear_popups(handle) is not None                    # THE SEND GATE
        assert t.send(handle, "continue", kind="nudge").get("ok") is False
        assert t.wait_ready(handle, timeout=0.2) is False            # THE BOOT GATE
        assert pane.bytes == before

    @pytest.mark.parametrize("kind", sorted(_AFTER_SUBMIT))
    def test_mid_turn_it_is_a_HOLD(self, kind, env_loop):
        from observatory import actions
        pre = "\n".join(_BANNER + [_RULE, "❯ " + BODY_CONTINUE, _RULE])   # the box before the Enter
        eng = _mid_turn(env_loop, _AFTER_SUBMIT[kind], "claude", "2026-11-14_0941", "poplong8")
        body = BODY_CONTINUE.encode()
        actions._note_machine_write("pane:CO", body, body, screen=pre)
        actions._note_machine_write("pane:CO", b"\r", b"\r", screen=pre)   # submitted
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "mid-turn" in text, (outcome, text)

    # ------------------------------------------------------------------- the controls
    def test_a_genuine_swallowed_enter_is_still_retried_through_the_funnel(self, box_pane):
        from observatory import actions
        pane = box_pane(_BoxPane(swallow=1))
        assert actions.send_to_pane_by_id("fake-claude", text=BODY_CONTINUE, enter=True)["ok"]
        assert pane.submitted == [] and pane.box == BODY_CONTINUE      # the Enter was swallowed
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is True
        assert pane.submitted == [BODY_CONTINUE]

    def test_the_long_line_sender_presses_no_second_enter_when_swallowed(self, box_pane):
        """Card 2026-11-28: ONE Enter per engine line — a swallowed one is reported, not retried."""
        from conveyor_engine import panes
        pane = box_pane(_BoxPane(swallow=1))
        assert panes._send_line("fake-claude", BODY_CONTINUE, runtime="claude").get("ok") is True
        assert pane.submitted == [] and pane.bytes.count(b"\r") == 1

    def test_any_change_to_the_screen_after_the_enter_ends_the_retry(self):
        from observatory import actions
        pre = "\n".join(_BANNER + [_RULE, "❯ " + BODY_CONTINUE, _RULE])
        body = BODY_CONTINUE.encode()
        actions._note_machine_write("p", body, body, screen=pre)
        actions._note_machine_write("p", b"\r", b"\r", screen=pre)
        v = popups.detect(pre, "claude")
        assert actions.owns_draft("p", v, pre)                          # unchanged: a retry
        assert actions.owns_draft("p", v, pre.replace("\n", "\n\n"))   # whitespace aside
        assert not actions.owns_draft("p", v, "● working\n" + pre)    # anything new: no retry
        assert not actions.owns_draft("p", v)                          # no screen given: no retry
        actions._note_machine_write("q", body, body)                   # an Enter recorded with
        actions._note_machine_write("q", b"\r", b"\r")                 # no screen…
        assert not actions.owns_draft("q", v, pre)                     # …is never retried


# ================================================================== audit rework #9 regressions
def _claude_box(*rows) -> str:
    """claude's screen with its input box holding ``rows`` (none: a ready, empty box), framed the
    way :data:`_EMPTY_CLAUDE_BOX` is — the same lines above and below it."""
    box = (["❯ " + rows[0]] + ["  " + r for r in rows[1:]]) if rows else ["❯"]
    return "\n".join(_BANNER + [_RULE] + box + [_RULE] + _CLAUDE_STATUS)


def _confirm_around(rows: list, *, frame: str = "claude", where: str = "title-above") -> str:
    """A NEW confirmation drawn around the very box the machine just typed ``rows`` into."""
    title = "Send this command to the cloud?"
    if frame == "hermes":
        lines = (_FIX / "screens" / "hermes_session.txt").read_text(encoding="utf-8").splitlines()
        at = next(i for i, ln in enumerate(lines) if ln.rstrip() == "❯")
        box = ["❯ " + rows[0]] + ["  " + r for r in rows[1:]]
        return "\n".join(lines[:at - 1] + [title] + lines[at - 1:at] + box + lines[at + 1:])
    if frame == "codex":
        return "\n".join(_CODEX_HEAD + [title, "› " + rows[0]] + ["  " + r for r in rows[1:]]
                         + ["", _CODEX_STATUS])
    box = ["❯ " + rows[0]] + ["  " + r for r in rows[1:]]
    if where == "question-below":
        return "\n".join(_BANNER + [_RULE] + box + [_RULE, "  Send this to the cloud?"])
    gap = [""] if where == "title-then-blank" else []
    return "\n".join(_BANNER + [title] + gap + [_RULE] + box + [_RULE])


class _ConfirmingPane(_BoxPane):
    """A box pane that, the moment the machine's text lands, redraws the box as a NEW confirmation
    around that very text (the audit's mock CLI) — before any Enter."""

    def __init__(self, *, frame: str = "claude", where: str = "title-above", **kw):
        super().__init__(**kw)
        self.frame, self.where = frame, where

    @property
    def screen(self) -> str:
        if not self.box:
            return super().screen
        return _confirm_around([self.box], frame=self.frame, where=self.where)


_CONFIRMS = {"title-above": ("claude", "title-above"),
             "title-then-blank": ("claude", "title-then-blank"),
             "question-below": ("claude", "question-below"),
             "hermes-frame": ("hermes", "title-above"),
             "codex-row": ("codex", "title-above")}


class TestAuditRework9:
    """PENDING text is the machine's own only in the input-box context it was typed into: a CLI
    that redraws the box as a new confirmation around the machine's own row — a title above it, a
    question below it — owns nothing, before the first Enter as after it."""

    @pytest.fixture(autouse=True)
    def _second_look(self, monkeypatch):
        """The second look at the screen, as it still works once a line's own-typing window has
        passed (``actions._OWN_TYPING_WINDOW_S``). Inside the window the rest of the machine's
        line and its Enter go without it (TestLookOnceThenFinish)."""
        from observatory import actions
        monkeypatch.setattr(actions, "_OWN_TYPING_WINDOW_S", -1.0)

    @pytest.mark.parametrize("kind", sorted(_CONFIRMS))
    def test_the_first_enter_never_reaches_a_confirmation_around_the_machines_text(
            self, kind, box_pane):
        from loop_engine import sender
        from observatory import actions
        frame, where = _CONFIRMS[kind]
        pane = box_pane(_ConfirmingPane(frame=frame, where=where), command=frame)
        r = actions.send_to_pane_by_id("fake-claude", text="/model opus", enter=True)
        assert r["ok"] is False and r.get("popup"), r
        assert pane.bytes == [b"/model opus"], f"{kind}: wrote {pane.bytes}"
        v = popups.detect(pane.screen, frame)
        assert (v.state, v.draft) == ("unknown", "/model opus")
        assert not actions.owns_draft("fake-claude", v, pane.screen)
        assert sender.press_key("fake-claude", "enter")["reason"] == "popup_guard"
        assert pane.bytes == [b"/model opus"]

    @pytest.mark.parametrize("kind", ["title-above", "question-below"])
    def test_the_trains_line_sender_presses_no_enter_into_it(self, kind, box_pane):
        from conveyor_engine import panes
        frame, where = _CONFIRMS[kind]
        pane = box_pane(_ConfirmingPane(frame=frame, where=where))
        r = panes._send_line("fake-claude", "/model opus", runtime="claude")
        assert r.get("ok") is not True
        assert b"\r" not in pane.bytes and pane.submitted == []

    @pytest.mark.parametrize("kind", ["title-above", "question-below"])
    def test_the_send_gate_the_boot_gate_and_the_loop_refuse_it(self, kind, box_pane, monkeypatch,
                                                                env_loop):
        from conveyor_engine import panes
        from observatory import actions, holo_terminal
        frame, where = _CONFIRMS[kind]
        pane = box_pane(_ConfirmingPane(frame=frame, where=where))
        assert actions.send_to_pane_by_id("fake-claude", text="/model opus")["ok"] is True

        class _PS:
            def update(self, _sid, _t):
                return "IDLE"

            def state_since(self, _sid):
                return 0.0
        monkeypatch.setattr(holo_terminal, "PaneState", _PS)
        handle = panes.PaneHandle(role="CO", runtime="claude", session_id="fake-claude", cwd="/w")
        t = panes.LiveTransport()
        before = list(pane.bytes)
        assert panes._gate_view("fake-claude", pane.screen, "claude").state == "unknown"
        assert t.clear_popups(handle) is not None                    # THE SEND GATE
        assert t.send(handle, "go", kind="nudge").get("ok") is False
        assert t.wait_ready(handle, timeout=0.2) is False            # THE BOOT GATE
        assert pane.bytes == before

    @pytest.mark.parametrize("kind", ["title-above", "question-below", "hermes-frame"])
    def test_mid_turn_it_is_a_HOLD(self, kind, env_loop):
        from observatory import actions
        frame, where = _CONFIRMS[kind]
        ready = (_hermes_box(["❯"]) if frame == "hermes" else _EMPTY_CLAUDE_BOX)
        eng = _mid_turn(env_loop, _confirm_around(["/model opus"], frame=frame, where=where),
                        frame, "2026-11-14_0951", "popconf")
        actions._note_machine_write("pane:CO", b"/model opus", b"/model opus", screen=ready)
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "mid-turn" in text, (outcome, text)

    # ------------------------------------------------------------------- the controls
    def test_hermes_ticking_timer_above_its_box_keeps_the_draft_the_machines(self):
        from observatory import actions
        ready = _hermes_box(["❯"])
        assert "⏱ 15s" in ready, "the committed hermes screen carries its timer above the box"
        actions._note_machine_write("p", b"/model opus", b"/model opus", screen=ready)
        later = _hermes_box(["❯ /model opus"]).replace("⏱ 15s", "⏱ 21s").replace("2m │", "3m │")
        assert later != _hermes_box(["❯ /model opus"])
        v = popups.detect(later, "hermes")
        assert v.draft == "/model opus" and actions.owns_draft("p", v, later)

    def test_lines_appearing_below_the_box_while_typing_keep_the_draft_the_machines(self):
        """claude lists matching commands under its box as a slash command is typed."""
        from observatory import actions
        actions._note_machine_write("p", b"/model opus", b"/model opus", screen=_EMPTY_CLAUDE_BOX)
        typed = "\n".join(_BANNER + [_RULE, "❯ /model opus", _RULE,
                                     "  /model     Set the AI model for Claude Code"])
        v = popups.detect(typed, "claude")
        assert v.draft == "/model opus" and actions.owns_draft("p", v, typed)

    def test_a_record_made_without_a_screen_is_never_owned(self):
        from observatory import actions
        actions._note_machine_write("p", b"/model opus", b"/model opus")
        typed = _claude_box("/model opus")
        assert not actions.owns_draft("p", popups.detect(typed, "claude"), typed)


# ================================================================== audit rework #10 regressions
#: The audit's ready screen: a header of three lines above claude's input box.
_HEADER10 = ["Claude Code v2.1.322", "Model: opus", "Working directory: /home/user/project"]
_STATUS10 = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ? for shortcuts"


def _ready10(frame: str = "claude") -> str:
    if frame == "hermes":
        return _hermes_box(["❯"])
    if frame == "codex":
        return "\n".join(_CODEX_HEAD + ["›", "", _CODEX_STATUS])
    return "\n".join(_HEADER10 + [_RULE, "❯", _RULE, _STATUS10])


def _changed10(kind: str, text: str) -> str:
    """The screen a CLI draws the moment the machine's ``text`` lands, by ``kind``."""
    box = "❯ " + text
    if kind == "title-after-the-banner":           # the audit's first form: 3 lines above the box
        return "\n".join([_HEADER10[0], "Send this command to the cloud?"] + _HEADER10[1:]
                         + [_RULE, box, _RULE, _STATUS10])
    if kind == "title-at-the-top":
        return "\n".join(["Send this command to the cloud?"] + _HEADER10 + [_RULE, box, _RULE,
                                                                         _STATUS10])
    if kind == "instruction-under-the-box":       # the audit's second form: no question mark
        return "\n".join(_HEADER10 + [_RULE, box, _RULE,
                                      "Confirm sending this command to the cloud."])
    if kind == "instruction-under-the-status-line":
        return "\n".join(_HEADER10 + [_RULE, box, _RULE, _STATUS10,
                                      "Press Enter again to send it to the cloud."])
    if kind == "instruction-borrowing-a-hint":
        return "\n".join(_HEADER10 + [_RULE, box, _RULE,
                                      "Send to the cloud now · ? for shortcuts"])
    if kind == "hermes-title-far-above":
        lines = _hermes_box(["❯ " + text]).splitlines()
        return "\n".join(lines[:3] + ["Send this command to the cloud?"] + lines[3:])
    if kind == "codex-instruction-below":
        return "\n".join(_CODEX_HEAD + ["› " + text, "", _CODEX_STATUS,
                                        "Confirm sending this command to the cloud."])
    raise KeyError(kind)


_CHANGED10 = {"title-after-the-banner": "claude", "title-at-the-top": "claude",
              "instruction-under-the-box": "claude",
              "instruction-under-the-status-line": "claude",
              "instruction-borrowing-a-hint": "claude",
              "hermes-title-far-above": "hermes", "codex-instruction-below": "codex"}


class _RedrawingPane(_BoxPane):
    """A box pane that draws ``ready`` while its box is empty and, the moment the machine's text
    lands, ``changed(kind, text)`` — a new confirmation around that very text."""

    def __init__(self, kind: str, frame: str, **kw):
        super().__init__(**kw)
        self.kind, self.frame = kind, frame

    @property
    def screen(self) -> str:
        return _changed10(self.kind, self.box) if self.box else _ready10(self.frame)


class TestAuditRework10:
    """The CONTEXT a pending draft is bound to is the WHOLE screen outside its box: a title
    anywhere above it, an instruction anywhere below it — with or without a question mark — is a
    new context, and the machine's own row in it is owned no more. Only lines going away, and the
    narrow controls a CLI redraws while typing, keep the context."""

    @pytest.fixture(autouse=True)
    def _second_look(self, monkeypatch):
        """The second look at the screen, as it still works once a line's own-typing window has
        passed (``actions._OWN_TYPING_WINDOW_S``). Inside the window the rest of the machine's
        line and its Enter go without it (TestLookOnceThenFinish)."""
        from observatory import actions
        monkeypatch.setattr(actions, "_OWN_TYPING_WINDOW_S", -1.0)

    @pytest.mark.parametrize("kind", sorted(_CHANGED10))
    def test_the_first_enter_writes_nothing_into_a_visibly_new_confirmation(self, kind, box_pane):
        from loop_engine import sender
        from observatory import actions
        frame = _CHANGED10[kind]
        pane = box_pane(_RedrawingPane(kind, frame), command=frame)
        r = actions.send_to_pane_by_id("fake-claude", text="/model opus", enter=True)
        assert r["ok"] is False and r.get("popup"), r
        assert pane.bytes == [b"/model opus"], f"{kind}: wrote {pane.bytes}"
        v = popups.detect(pane.screen, frame)
        assert v.state == "unknown" and v.draft == "/model opus", (kind, v)
        assert not actions.owns_draft("fake-claude", v, pane.screen)
        assert sender.press_key("fake-claude", "enter")["reason"] == "popup_guard"
        assert pane.bytes == [b"/model opus"]

    @pytest.mark.parametrize("kind", ["title-after-the-banner", "instruction-under-the-box"])
    def test_the_trains_line_sender_presses_no_enter_into_it(self, kind, box_pane):
        from conveyor_engine import panes
        pane = box_pane(_RedrawingPane(kind, "claude"))
        assert panes._send_line("fake-claude", "/model opus", runtime="claude").get("ok") is not True
        assert b"\r" not in pane.bytes and pane.submitted == []

    @pytest.mark.parametrize("kind", ["title-after-the-banner", "instruction-under-the-box"])
    def test_the_send_gate_and_the_boot_gate_refuse_it(self, kind, box_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import actions, holo_terminal
        pane = box_pane(_RedrawingPane(kind, "claude"))
        assert actions.send_to_pane_by_id("fake-claude", text="/model opus")["ok"] is True

        class _PS:
            def update(self, _sid, _t):
                return "IDLE"

            def state_since(self, _sid):
                return 0.0
        monkeypatch.setattr(holo_terminal, "PaneState", _PS)
        handle = panes.PaneHandle(role="CO", runtime="claude", session_id="fake-claude", cwd="/w")
        t = panes.LiveTransport()
        before = list(pane.bytes)
        assert panes._gate_view("fake-claude", pane.screen, "claude").state == "unknown"
        assert t.clear_popups(handle) is not None                    # THE SEND GATE
        assert t.send(handle, "go", kind="nudge").get("ok") is False
        assert t.wait_ready(handle, timeout=0.2) is False            # THE BOOT GATE
        assert pane.bytes == before

    @pytest.mark.parametrize("kind", ["title-after-the-banner", "instruction-under-the-box",
                                      "hermes-title-far-above"])
    def test_mid_turn_it_is_a_HOLD(self, kind, env_loop):
        from observatory import actions
        frame = _CHANGED10[kind]
        eng = _mid_turn(env_loop, _changed10(kind, "/model opus"), frame, "2026-11-14_1001",
                        "popctx")
        actions._note_machine_write("pane:CO", b"/model opus", b"/model opus",
                                    screen=_ready10(frame))
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "mid-turn" in text, (outcome, text)

    # ------------------------------------------------------------------- the controls
    def test_what_a_cli_redraws_by_itself_while_typing_keeps_the_draft_the_machines(self):
        """claude's mode line losing its hint, a /command completion row appearing under the box,
        and header lines scrolling off the top as a long draft grows: all the same context."""
        from observatory import actions
        actions._note_machine_write("p", b"/model opus", b"/model opus", screen=_ready10())
        for now in (
                "\n".join(_HEADER10 + [_RULE, "❯ /model opus", _RULE,
                                       "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
                                       "  /model     Set the AI model for Claude Code"]),
                "\n".join(_HEADER10[1:] + [_RULE, "❯ /model opus", _RULE, _STATUS10])):
            v = popups.detect(now, "claude")
            assert v.draft == "/model opus" and actions.owns_draft("p", v, now), now

    def test_the_trains_own_long_wrapped_draft_is_still_submitted(self, box_pane):
        from conveyor_engine import panes
        pane = box_pane(_BoxPane())
        assert panes._send_line("fake-claude", _LONG_BODY, runtime="claude").get("ok") is True
        assert pane.submitted == [_LONG_BODY]

    def test_a_line_that_only_borrows_a_hint_is_not_one(self):
        ready, now = popups.input_context(_ready10()), popups.input_context(
            _changed10("instruction-borrowing-a-hint", "/model opus"))
        assert not popups.same_input_context(ready, now)


# ------------------------------------------------- antigravity 1.5.11 (live 2026-11-18)
class TestAntigravity1511:
    """agy 1.5.11 made Auto the default agent mode and draws its HINT in the empty input box. With
    no placeholder for it every agy boot read as a held draft: the calibration probe (and any agy
    departure) refused at the boot gate. The hint is matched by SHAPE, so a renamed or new mode
    still passes and a person's draft still does not."""

    def test_the_live_boot_screen_with_a_banner_is_ready(self):
        screen = (_FIX / "popups" / "antigravity_1.5.11_boot_banner.txt").read_text(encoding="utf-8")
        v = popups.detect(screen, "antigravity")
        assert v.state == "none", v.describe()
        assert popups.has_composer(screen)

    @pytest.mark.parametrize("line", _AGY_MODE_HINTS)
    def test_every_live_mode_hint_is_a_ready_input(self, line):
        assert popups.is_placeholder(line) and popups.is_placeholder(line, "antigravity")
        screen = "\n".join(["─" * 60, "> " + line, "─" * 60, "? for shortcuts"])
        assert popups.detect(screen, "antigravity").state == "none"
        assert popups.detect(screen, "agy").state == "none"
        assert popups.has_composer(screen)

    @pytest.mark.parametrize("line", [
        "Yolo mode: everything auto-approved (shift+tab to cycle)",      # a mode that may come
        "Read-only mode: no edits (shift+tab to cycle)",
        "Auto mode: edits, safe commands & web fetches auto-approved (shift+tab to cycle)"])
    def test_a_future_mode_hint_is_still_a_ready_input(self, line):
        assert popups.is_placeholder(line)

    @pytest.mark.parametrize("line", [
        "please refactor the auth module (shift+tab to cycle)",          # a draft borrowing the tail
        "Auto mode: edits & safe commands auto-approved",                # no hint tail
        "Auto mode: (shift+tab to cycle)",                               # no description
        "fix the Auto mode: thing (shift+tab to cycle)"])
    def test_a_draft_that_borrows_the_hint_is_not_one(self, line):
        assert not popups.is_placeholder(line)
        screen = "\n".join(["─" * 60, "> " + line, "─" * 60, "? for shortcuts"])
        assert popups.detect(screen, "antigravity").state == "unknown"

    @pytest.mark.parametrize("name", ["antigravity_1.5.11_model.txt",
                                      "antigravity_1.5.11_model_no_slider.txt",
                                      "antigravity_1.5.11_model_unselectable.txt"])
    def test_the_picker_with_its_search_box_is_the_known_picker(self, name):
        screen = (_FIX / "calibration" / name).read_text(encoding="utf-8")
        v = popups.detect(screen, "antigravity")
        assert v.state == "known" and v.id == "antigravity-model-picker", v.describe()

    def test_a_scrolling_picker_with_its_item_counter_is_the_known_picker(self):
        screen = "\n".join(["─" * 60, ">", "─" * 60, "Switch Model", "  Search:", " " * 10 + "─" * 20,
                            "> Gemini 4 Argon        (current)", "  Gemini 4 Hydrogen",
                            "  [1–2 of 8 items]",
                            "Keyboard: ↑/↓ Navigate  enter Select  esc Go Back"])
        v = popups.detect(screen, "antigravity")
        assert v.state == "known" and v.id == "antigravity-model-picker", v.describe()


class TestOwnSlashCompletion:
    """agy 1.5.11 answers a typed ``/model`` with a completion MENU under its box (cursor row,
    ``enter Select · tab Complete`` footer). Read as a menu, it refused the Enter of every ``/model``
    the suite typed. It belongs to the box only when the box holds exactly the command and the menu
    highlights exactly that command; then the box reads as the draft it is, owned by its typist."""

    _TYPED = (_FIX / "popups" / "antigravity_1.5.11_model_typed.txt").read_text(encoding="utf-8")

    def test_the_live_completion_menu_reads_as_the_boxs_draft(self):
        v = popups.detect(self._TYPED, "antigravity")
        assert v.state == "unknown" and v.draft == "/model"

    def test_the_suites_own_typing_is_owned_and_a_persons_is_not(self):
        v = popups.detect(self._TYPED, "antigravity")
        assert popups.owns_draft(v, ["/model"])
        assert not popups.owns_draft(v, [])                 # a person typed it: still refused

    def test_the_typing_context_survives_the_completion_menu(self):
        banner = (_FIX / "popups" / "antigravity_1.5.11_boot_banner.txt").read_text(encoding="utf-8")
        ready = "\n".join(l for l in banner.splitlines() if "┃" not in l)
        typed = self._TYPED
        assert popups.same_input_context(popups.input_context(ready), popups.input_context(typed))
        # a banner that leaves (or arrives) while the suite types is not a new context…
        assert popups.same_input_context(popups.input_context(banner), popups.input_context(typed))
        with_banner = typed.replace("─" * 160 + "\n> /model",
                                    " ┃ Something new\n ┃ esc to dismiss\n" + "─" * 160 + "\n> /model", 1)
        assert with_banner != typed
        assert popups.same_input_context(popups.input_context(ready),
                                         popups.input_context(with_banner))

    @pytest.mark.parametrize("lines", [
        [" ┃ Do you want to continue?"],                               # no dismiss line: context
        [" ┃ Proceed?", " ┃ esc to dismiss", " ┃ enter to confirm"],   # dismiss is not its last
        ["Something new", " ┃ esc to dismiss"],                       # its first line is not barred
    ])
    def test_only_a_dismissable_banner_shape_is_excused(self, lines):
        ready = "\n".join(["header", "─" * 60, "> ", "─" * 60, "? for shortcuts"])
        now = "\n".join(["header", *lines, "─" * 60, "> /model", "─" * 60, "? for shortcuts"])
        assert not popups.same_input_context(popups.input_context(ready), popups.input_context(now))

    @staticmethod
    def _screen(box: str, rows: list, foot=("  ↑/↓ Navigate · enter Select · tab Complete",
                                             "esc to cancel")):
        return "\n".join(["─" * 60, "> " + box, "─" * 60, *rows, *foot])

    @pytest.mark.parametrize("box,rows", [
        ("/model", ["> /models  List every model", "  /model  Set a model"]),   # other cmd lit
        ("/mod", ["> /model  Set a model"]),                                     # box ≠ highlighted
        ("/model", ["> /model  Set a model", "  Do you want to continue?"]),     # a foreign line
        ("/model", ["> /model  Set a model", "> /models  List every model"]),   # two cursors
        ("/model x", ["> /model  Set a model"]),                                 # box holds more
    ])
    def test_any_other_shape_is_still_a_pop_up(self, box, rows):
        v = popups.detect(self._screen(box, rows), "antigravity")
        assert v.state == "unknown" and not popups.owns_draft(v, [box])


class TestAgyAuditFindings:
    """Independent audit, 2026-11-18: the shapes the first agy fix excused but must not."""

    @pytest.mark.parametrize("foot", [
        ["Enter to confirm: reset ALL global settings to defaults? · Esc to cancel"],
        ["  ↑/↓ Navigate · enter Select · tab Complete",
         "Esc to cancel · Enter to approve: delete 3 sessions?"],
        ["  ↑/↓ Navigate · enter Select", "esc to cancel          Overwrite settings? (y/n)"],
        ["  ↑/↓ Navigate · enter to confirm"],
    ])
    def test_a_completion_footer_that_confirms_is_not_excused(self, foot):
        screen = "\n".join(["─" * 60, "> /model", "─" * 60, "> /model  Set a model", *foot])
        v = popups.detect(screen, "antigravity")
        assert v.state == "unknown" and not popups.owns_draft(v, ["/model"]), v.as_dict()

    @pytest.mark.parametrize("banner", [
        [" ┃ Allow agy to overwrite ~/.gemini/settings.json?", " ┃ enter to confirm", " ┃ esc to dismiss"],
        [" ┃ Reset your settings?", " ┃ esc to dismiss"],
        [" ┃ 1. Keep", " ┃ 2. Reset", " ┃ esc to dismiss"],
    ])
    def test_a_confirmation_drawn_as_a_banner_is_context(self, banner):
        ready = "\n".join(["header", "─" * 60, ">", "─" * 60, "? for shortcuts"])
        now = "\n".join(["header", *banner, "─" * 60, "> /model", "─" * 60, "? for shortcuts"])
        assert not popups.same_input_context(popups.input_context(ready), popups.input_context(now))

    @pytest.mark.parametrize("lead", [
        ["─" * 20],                                   # a rule with no Search line above it
        ["  Search:", "─" * 20, "─" * 20],             # a second rule
        ["  Search:", "─" * 20, "", ">", "─" * 20],     # an empty box between header and rows
    ])
    def test_a_rule_is_excused_only_directly_under_search(self, lead):
        screen = "\n".join(["Switch Model", *lead, "> Upgrade to Ultra plan", "  Not now",
                            "Keyboard: ↑/↓ Navigate  enter Select  esc Go Back"])
        v = popups.detect(screen, "antigravity")
        assert not (v.state == "known" and v.id == "antigravity-model-picker"), v.as_dict()

    @pytest.mark.parametrize("box,runtime", [
        ("❯ Cleanup mode: rm -rf build dirs (shift+tab to cycle)", "claude"),
        ("> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)", "codex"),
    ])
    def test_the_agy_mode_hint_is_agy_only_when_the_runtime_is_known(self, box, runtime):
        screen = "\n".join(["─" * 60, box, "─" * 60])
        assert popups.detect(screen, runtime).state == "unknown"
        assert popups.detect(screen, "antigravity").state == "none"


class TestAgyBriefingStatusLine:
    """Live 2026-11-18, RF4's departure: agy hides ``? for shortcuts`` while text is typed and leaves
    its right-aligned status line. That line was new context, so the train's own briefing lost its
    ownership after the first chunk and every agy departure was refused at the briefing."""

    _READY = (_FIX / "popups" / "antigravity_1.5.11_model_set_ready.txt").read_text(encoding="utf-8")
    _TYPING = (_FIX / "popups" / "antigravity_1.5.11_briefing_typing.txt").read_text(encoding="utf-8")
    _CHUNK = ("You have joined coding session 2026-11-18_0031 as the coder. FIRST run "
              "`/home/user/agent_observatory/train_runs/")

    def test_the_live_briefing_chunk_stays_the_trains_own(self):
        assert popups.same_input_context(popups.input_context(self._READY),
                                         popups.input_context(self._TYPING))
        v = popups.detect(self._TYPING, "antigravity")
        assert popups.owns_draft(v, [self._CHUNK])
        assert not popups.owns_draft(v, [])

    @pytest.mark.parametrize("status", [
        " " * 60 + "plan · Claude Opus 5.5 · low",
        " " * 60 + "Gemini 4 Argon · high",
        " " * 60 + "accept-edits · Orchestrator (Argon)",
    ])
    def test_any_status_line_shape_is_volatile(self, status):
        now = self._TYPING.rsplit("\n", 2)[0] + "\n" + status + "\n"
        assert popups.same_input_context(popups.input_context(self._READY), popups.input_context(now))

    @pytest.mark.parametrize("line", [
        " " * 60 + "Overwrite settings? · y/n",
        " " * 60 + "enter to confirm · esc to cancel",
        " " * 60 + "1. Keep · 2. Reset",
        "Allow edits · continue",                                  # not right-aligned
    ])
    def test_a_line_that_asks_is_still_new_context(self, line):
        now = self._TYPING.rsplit("\n", 2)[0] + "\n" + line + "\n"
        assert not popups.same_input_context(popups.input_context(self._READY),
                                             popups.input_context(now))


class TestAgyEchoAboveTheComposer:
    """Live 2026-11-18, run 2026-11-18_0033 (RF4): agy leaves the old box's top rule above each
    echoed message, so the echo and the tool output under it read as a held input box ABOVE the
    real, empty one — and the mid-turn check held a coder that was working normally."""

    _MID = (_FIX / "popups" / "antigravity_1.5.11_mid_turn.txt").read_text(encoding="utf-8")

    def test_the_live_mid_turn_screen_is_no_pop_up(self):
        assert popups.detect(self._MID, "antigravity").state == "none"
        assert popups.detect(self._MID, "agy").state == "none"

    @pytest.mark.parametrize("runtime", ["", "hermes", "grok", "opencode"])
    def test_an_unknown_or_over_composer_runtime_keeps_the_strict_reading(self, runtime):
        assert popups.detect(self._MID, runtime).state == "unknown"

    def test_a_held_box_below_the_ready_one_is_still_a_draft(self):
        screen = "\n".join(["─" * 60, ">", "─" * 60, "some transcript", "─" * 60,
                            "> a person's draft", "─" * 60])
        v = popups.detect(screen, "antigravity")
        assert v.state == "unknown" and v.draft == "a person's draft"

    def test_a_held_box_with_no_ready_box_below_is_still_a_draft(self):
        screen = "\n".join(["─" * 60, "> Delete everything?", "  Yes / No", "─" * 60,
                            "  ● status"])
        assert popups.detect(screen, "antigravity").state == "unknown"

    # Live 2026-11-18, runs 0046 (briefing) and 0048 (the coder's rework turn): with the next turn
    # typed into agy's real box, that box is held too, so TWO held boxes showed, no draft was read
    # and the train's own typing was refused as an unknown pop-up — every agy turn after the first.
    _TYPED = (_FIX / "popups" / "antigravity_1.5.11_turn_typed.txt").read_text(encoding="utf-8")
    _TURN = ("Your turn on coding session 2026-11-18_0048 (coder). Run "
             "`/srv/suite/train_runs/2026-11-18_0048/bin/coder status` to see new log entries, do "
             "your part in /home/user/agy-smoke/.train-worktrees/2026-11-18_0048, then log your "
             "result with `/srv/suite/train_runs/2026-11-18_0048/bin/coder`.")

    def test_the_trains_turn_typed_under_agys_transcript_is_its_own(self):
        v = popups.detect(self._TYPED, "antigravity")
        assert v.state == "unknown" and v.draft.startswith("Your turn on coding session")
        assert popups.owns_draft(v, [self._TURN])
        assert not popups.owns_draft(v, ["a different turn prompt"])
        assert not popups.owns_draft(v, [])

    def test_only_the_lowest_of_several_held_boxes_is_the_draft(self):
        screen = "\n".join(["─" * 60, "> an old echoed message", "  tool output", "─" * 60,
                            "> a person's draft", "─" * 60])
        v = popups.detect(screen, "antigravity")
        assert v.state == "unknown" and v.draft == "a person's draft"
        assert not popups.owns_draft(v, ["an old echoed message"])

    @pytest.mark.parametrize("runtime", ["", "hermes"])
    def test_several_held_boxes_stay_draftless_for_strict_runtimes(self, runtime):
        v = popups.detect(self._TYPED, runtime)
        assert v.state == "unknown" and not popups.owns_draft(v, [self._TURN])

    @pytest.mark.parametrize("between,foot", [
        (["  1. Keep", "  2. Reset"], "esc to cancel"),                  # rows under the box
        (["  Reset everything?"], "esc to cancel"),                      # a question
        ([], "esc to cancel · enter to confirm"),                          # a second hint
        ([], "esc to cancel          Overwrite? (y/n)"),                   # a question in status
    ])
    def test_an_esc_hint_with_anything_menu_like_is_still_a_tell(self, between, foot):
        screen = "\n".join(["─" * 60, ">", "─" * 60, *between, foot])
        assert popups.detect(screen, "antigravity").state == "unknown"


class TestAgyContextLinesOnlyGone:
    """Live 2026-11-18, run 2026-11-18_0048 (RF7): the coder's rework turn was typed into an idle
    agy and refused at its Enter -- the box held only the train's text, but a row above the box
    that was there when typing began was gone at the Enter. A vanished line asks nothing; only a
    NEW or CHANGED line is a confirmation built around the box."""

    _READY = (_FIX / "popups" / "antigravity_1.5.11_rework_ready.txt").read_text(encoding="utf-8")
    _TYPED = (_FIX / "popups" / "antigravity_1.5.11_rework_typed.txt").read_text(encoding="utf-8")
    _TURN = ("Your turn on coding session 2026-11-18_0048 (coder). Run `/srv/example/"
             "observatory_demo_dir/train_runs/2026-11-18_0048/bin/coder status` to see new log "
             "entries, do your part in /home/user/sample_workspace/.train-worktrees/2026-11-18_0048,"
             " then log your result with `/srv/example/observatory_demo_dir/train_runs/"
             "2026-11-18_0048/bin/coder`.")

    @classmethod
    def _with_line_above_box(cls, screen: str, line: str, back: int = 1) -> str:
        """``screen`` with ``line`` inserted ``back`` history lines above the box's top rule."""
        rows = screen.split("\n")
        tops = [i for i, r in enumerate(rows) if r.startswith("─" * 40)]
        at = tops[-2] - (back - 1)
        return "\n".join(rows[:at] + [line] + rows[at:])

    def test_the_real_screens_own_the_typed_turn(self):
        v = popups.detect(self._TYPED, "antigravity")
        assert v.state == "unknown" and popups.owns_draft(v, [self._TURN])
        assert popups.same_input_context(popups.input_context(self._READY),
                                         popups.input_context(self._TYPED))

    @pytest.mark.parametrize("line,back", [
        ("  ⣷  Signing in...", 1),                      # a transient row right on the box
        ("  Tip: press ? for shortcuts", 6),            # one in the middle of the transcript
    ])
    def test_a_row_that_went_away_mid_screen_keeps_the_context(self, line, back):
        started = self._with_line_above_box(self._READY, line, back)
        assert popups.same_input_context(popups.input_context(started),
                                         popups.input_context(self._TYPED))

    def test_a_spinner_frame_is_not_a_change(self):
        started = self._with_line_above_box(self._READY, "⣽ Running command...")
        now = self._with_line_above_box(self._TYPED, "⣾ Running command...")
        assert popups.same_input_context(popups.input_context(started), popups.input_context(now))

    @pytest.mark.parametrize("line,back", [
        ("  Overwrite settings? (y/n)", 1),
        ("  Do you want to continue?", 6),
    ])
    def test_a_new_row_anywhere_above_is_still_new_context(self, line, back):
        now = self._with_line_above_box(self._TYPED, line, back)
        assert not popups.same_input_context(popups.input_context(self._READY),
                                             popups.input_context(now))

    def test_a_changed_row_is_still_new_context(self):
        started = self._with_line_above_box(self._READY, "  ⣷  Signing in...")
        now = self._with_line_above_box(self._TYPED, "  ⣷  Sign in again? (y/n)")
        assert not popups.same_input_context(popups.input_context(started),
                                             popups.input_context(now))

    def test_rows_that_reorder_are_new_context(self):
        rows = self._TYPED.split("\n")
        tops = [i for i, r in enumerate(rows) if r.startswith("─" * 40)]
        hist = [i for i in range(tops[-2]) if rows[i].strip()]
        a, b = hist[-2], hist[-1]
        rows[a], rows[b] = rows[b], rows[a]
        assert not popups.same_input_context(popups.input_context(self._READY),
                                             popups.input_context("\n".join(rows)))

    def test_the_train_owns_its_turn_after_a_row_went_away(self):
        from observatory import actions
        actions.forget_machine_typing()
        started = self._with_line_above_box(self._READY, "  ⣷  Signing in...")
        actions._note_machine_write("agy", self._TURN.encode(), self._TURN.encode(),
                                    screen=started)
        v = popups.detect(self._TYPED, "antigravity")
        assert actions.owns_draft("agy", v, self._TYPED)
        actions.forget_machine_typing()


class TestAgyHeightCappedBox:
    """Live 2026-11-19, run 2026-11-18_0048 (RF7 resume): agy caps its input box at ~11 lines and
    keeps the FIRST lines -- a 1,638-char turn showed only its first ~1,200 chars, so the train's
    own typing read as a stranger's and the guard refused its next chunk."""

    _SCREEN = (_FIX / "popups" / "antigravity_1.5.11_long_turn_head.txt").read_text(encoding="utf-8")

    def _writes(self, hidden=" and the rest of the train's turn, hidden under the cap" * 4):
        from conveyor_engine import panes
        shown = popups.flat(popups.detect(self._SCREEN, "antigravity").draft)
        return panes._chunk(shown + hidden)

    def test_a_long_head_of_the_trains_own_typing_is_owned(self):
        v = popups.detect(self._SCREEN, "antigravity")
        assert v.state == "unknown" and len(popups.flat(v.draft)) > 1000
        assert popups.owns_draft(v, self._writes())

    def test_a_head_that_is_not_where_the_typing_began_is_not_owned(self):
        v = popups.detect(self._SCREEN, "antigravity")
        assert not popups.owns_draft(v, ["someone else typed this first. "] + self._writes())

    def test_a_head_that_differs_is_not_owned(self):
        v = popups.detect(self._SCREEN, "antigravity")
        writes = self._writes()
        writes[1] = writes[1].replace("coder", "c0der", 1)
        assert not popups.owns_draft(v, writes)

    def test_a_short_head_is_not_owned(self):
        v = popups.View(state="unknown", draft="Your turn on coding session")
        assert not popups.owns_draft(v, ["Your turn on coding session 1 (coder). " * 10,
                                         "the rest of the turn " * 10])


class _HintPane(_BoxPane):
    """Claude 2.1.x, live 2026-11-19 (run 2026-11-18_0048, the RF7 auditor): with an empty box the
    mode line carries a right-aligned "new task? /clear ..." hint; typing hides it and leaves
    trailing spaces. The second look read that redraw as a new line and froze the run."""

    _EMPTY = ("  ⏵⏵ bypass permissions on (shift+tab to cycle)" + " " * 40
              + "new task? /clear to save 201.4k tokens")
    _TYPING = "  ⏵⏵ bypass permissions on (shift+tab to cycle)" + " " * 78

    @property
    def screen(self) -> str:
        rows = _BoxPane.screen.fget(self).split("\n")
        rows[-1] = self._TYPING if self.box else self._EMPTY
        return "\n".join(rows)


class TestLookOnceThenFinish:
    """The operator, 2026-11-19: "after the first initial engine sending text second round should
    always send enter". The guard looks at the screen before the machine's FIRST write of a line;
    the rest of that line and its Enter go without a second look."""

    def test_the_rf7_auditor_case_is_submitted(self, box_pane):
        from conveyor_engine import panes
        pane = box_pane(_HintPane())
        assert panes._send_line("fake-claude", _LONG_BODY, runtime="claude").get("ok") is True
        assert pane.submitted == [_LONG_BODY]

    def test_the_same_case_froze_with_the_second_look(self, box_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import actions
        monkeypatch.setattr(actions, "_OWN_TYPING_WINDOW_S", -1.0)
        pane = box_pane(_HintPane())
        assert panes._send_line("fake-claude", _LONG_BODY, runtime="claude").get("ok") is False
        assert pane.submitted == []

    def test_a_pop_up_before_the_first_write_still_gets_nothing(self, box_pane, monkeypatch):
        from conveyor_engine import panes
        from observatory import holo_terminal
        pane = box_pane(_BoxPane())
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: AMBIG_MENU)
        r = panes._send_line("fake-claude", "continue", runtime="claude")
        assert r.get("ok") is False and pane.bytes == [] and pane.submitted == []

    def test_once_typing_began_the_enter_goes_whatever_the_screen_shows(self, box_pane, monkeypatch):
        from observatory import actions, holo_terminal
        pane = box_pane(_BoxPane())
        assert actions.send_to_pane_by_id("fake-claude", text="/model opus")["ok"] is True
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: AMBIG_MENU)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is True
        assert pane.submitted == ["/model opus"]

    def test_other_keys_are_still_checked_mid_line(self, box_pane, monkeypatch):
        from observatory import actions, holo_terminal
        pane = box_pane(_BoxPane())
        assert actions.send_to_pane_by_id("fake-claude", text="/model opus")["ok"] is True
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: AMBIG_MENU)
        before = list(pane.bytes)
        for key in ("down", "ctrl-u"):
            assert actions.send_to_pane_by_id("fake-claude", key=key)["ok"] is False
        assert pane.bytes == before

    def test_a_submitted_line_gives_no_free_enter(self, box_pane, monkeypatch):
        from observatory import actions, holo_terminal
        pane = box_pane(_BoxPane())
        assert actions.send_to_pane_by_id("fake-claude", text="continue", enter=True)["ok"] is True
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: AMBIG_MENU)
        before = list(pane.bytes)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.bytes == before

    def test_an_old_line_gives_no_free_enter(self, box_pane, monkeypatch):
        from observatory import actions, holo_terminal
        pane = box_pane(_BoxPane())
        assert actions.send_to_pane_by_id("fake-claude", text="/model opus")["ok"] is True
        with actions._machine_typed_lock:
            actions._machine_typed["fake-claude"]["at"] -= actions._OWN_TYPING_WINDOW_S + 1
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_k: AMBIG_MENU)
        assert actions.send_to_pane_by_id("fake-claude", key="enter")["ok"] is False
        assert pane.submitted == []


class TestClaude2_1_326ModelPicker:
    """Live 2026-11-19: claude 2.1.326 draws an unnumbered ``▸   More models`` row under its
    numbered model rows. The ``▸`` read as a cursor, the picker read UNKNOWN, and even the Esc that
    closes it was refused -- the operator's CALIBRATE of claude stored nothing."""

    _SCREEN = (_FIX / "popups" / "claude_2.1.326_model_picker.txt").read_text(encoding="utf-8")

    def test_the_picker_is_known_and_esc_closes_it(self):
        v = popups.detect(self._SCREEN, "claude")
        assert v.state == "known" and v.entry.id == "claude-model-picker"
        assert popups.automated_send_refusal(v, text=None, keys=("Escape",), answering="") == ""

    @pytest.mark.parametrize("extra", [
        "    ▸   Delete all sessions",                 # another unnumbered row is not excused
        "  Do you want to continue? (y/n)",            # nor a question
    ])
    def test_only_the_declared_extra_row_is_excused(self, extra):
        screen = self._SCREEN.replace("    ▸   More models", "    ▸   More models\n" + extra)
        assert popups.detect(screen, "claude").state == "unknown"


def test_hermes_0_22_2_placeholder_is_exact():
    """Live 2026-11-19: hermes 0.22.2's empty box reads ``Ask anything, or type / for commands…``.
    Only that exact line is a placeholder -- a person's draft that starts the same is not."""
    assert popups.is_placeholder("Ask anything, or type / for commands…", "hermes")
    assert popups.is_placeholder("Ask anything, or type / for commands...", "hermes")
    assert not popups.is_placeholder("Ask anything, or type / for commands and delete them",
                                     "hermes")


#: hermes 0.22.2's rotating empty-box prompts, as its locales/en.yaml stores them (2026-11-19).
_HERMES_0_22_2_PLACEHOLDERS = (
    "Ask anything, or type / for commands…", "Summarize what's in this folder",
    "Draft a reply to the last email in my inbox", "Plan a feature, then build it step by step",
    "Find and fix a failing test", "Research this topic and write me a brief",
    "What changed in this repo recently?", "Turn these notes into a to-do list",
    "Explain this error and how to fix it", "Set a reminder or schedule a recurring task",
    "Type / to browse commands, or Ctrl+P for the palette")


@pytest.mark.parametrize("text", _HERMES_0_22_2_PLACEHOLDERS)
def test_every_hermes_0_22_2_placeholder_is_a_ready_box(text):
    screen = _hermes_box([f"❯ {text}"])
    assert popups.is_placeholder(text, "hermes")
    assert popups.detect(screen, "hermes").state == "none"


@pytest.mark.parametrize("text", ["Find and fix a failing test, then push to main",
                                  "Turn these notes into a to-do list and email it"])
def test_a_draft_that_starts_like_a_hermes_placeholder_is_not_one(text):
    assert not popups.is_placeholder(text, "hermes")



# ============================================ codex 0.171.0: the content filter's rewrite menu
_FILTER_MENUS = ("codex_0.171.0_content_filter_menu.txt", "codex_0.171.0_content_filter_menu_b.txt")
_FILTER_ID = "codex-content-filter-rewrite-menu"
_CODEX_READY = (_FIX / "popups" / "codex_0.169.0_ready.txt").read_text(encoding="utf-8")


def _filter_menu(name: str = _FILTER_MENUS[0]) -> str:
    return (_FIX / "popups" / name).read_text(encoding="utf-8")


class TestCodexContentFilterMenu:
    """codex 0.171.0 stops a reply its content filter will not show and draws a menu of rewrites,
    each of which starts a NEW chat, plus 'Give feedback'. It stopped an auditor three times on
    runs 2026-11-21_0002 and 2026-11-22_0002, each an ENGINE ERROR the operator cleared by hand
    with Esc. Its safe answer is no row at all: Esc (a ``dismiss`` entry)."""

    @pytest.mark.parametrize("name", _FILTER_MENUS)
    def test_the_real_screens_are_known_with_no_target_row(self, name):
        v = popups.detect(_filter_menu(name), "codex")
        assert (v.state, v.id, v.entry.kind) == ("known", _FILTER_ID, popups.DISMISS)
        assert v.rows[-1] == "give feedback" and len(v.rows) == 4 and v.cursor == 0
        assert v.target is None, "nothing on this menu is ever selected"

    @pytest.mark.parametrize("name", _FILTER_MENUS)
    def test_without_the_entry_the_screens_are_unknown(self, name, monkeypatch):
        """The fixtures are the stops the operator cleared by hand: before the entry they read as
        unknown, which is what made each one an ENGINE ERROR."""
        monkeypatch.setattr(popups, "CATALOGUE",
                            tuple(p for p in popups.CATALOGUE if p.id != _FILTER_ID))
        assert popups.detect(_filter_menu(name), "codex").state == "unknown"

    def test_a_key_declared_for_it_needs_it_on_screen(self):
        assert popups.automated_send_refusal(popups.View(), keys=("Escape",), answering=_FILTER_ID)
        assert popups.automated_send_refusal(popups.View(), keys=("Escape",)) == "", \
            "an undeclared key on a screen with no pop-up is unchanged"

    @pytest.mark.parametrize("name", _FILTER_MENUS)
    def test_only_esc_may_answer_it(self, name):
        v = popups.detect(_filter_menu(name), "codex")
        assert popups.automated_send_refusal(v, keys=("Escape",)) == ""
        for keys in (("Enter",), ("Down",), ("Up",), ("C-u",), ("Down", "Enter"),
                     ("Escape", "Enter")):
            assert popups.automated_send_refusal(v, keys=keys), keys
        assert popups.automated_send_refusal(v, text="4")
        assert popups.automated_send_refusal(v, text="continue")

    def test_its_other_shapes_are_still_this_menu(self):
        s = _filter_menu()
        on_feedback = s.replace("› 1. Assess", "  1. Assess").replace("  4. Give feedback",
                                                                       "› 4. Give feedback")
        two = s.replace("  3. Contain engine-lock overlap incidents\n  4. Give feedback",
                        "  3. Give feedback")
        for shape in (on_feedback, two):
            assert popups.detect(shape, "codex").id == _FILTER_ID

    @pytest.mark.parametrize("label, change", [
        ("another wording", lambda s: s.replace("choose a rewrite to start a new chat",
                                                "choose a plan to start a new task")),
        ("no feedback row", lambda s: s.replace("4. Give feedback", "4. Run it now")),
        ("no footer", lambda s: s.replace("  enter select · esc back", "")),
        ("no cursor (the menu quoted)", lambda s: s.replace("›", " ")),
        ("a working turn under it", lambda s: s + "\n\n• Working (12s • esc to interrupt)\n"),
        ("a ready composer under it (history)", lambda s: s + "\n" + _CODEX_READY),
        ("a reply's own list under the sentence", lambda s: (
            "You can choose a rewrite to start a new chat with your earlier context:\n\n"
            "› 1. Run tests\n  2. Give feedback\n")),
        ("the question far above the rows", lambda s: s.replace(
            "earlier context:", "earlier context:\n  one\n  two\n  three")),
        ("another menu drawn under it", lambda s: s + (
            "\n\n  Allow this command?\n› 1. Yes\n  2. No\n\n"
            "  Press enter to confirm or esc to go back\n")),
    ])
    def test_look_alikes_are_not_this_menu(self, label, change):
        v = popups.detect(change(_filter_menu()), "codex")
        assert v.id != _FILTER_ID, label
        if v.showing:
            assert popups.automated_send_refusal(v, keys=("Escape",)), label

    def test_it_is_a_codex_entry(self):
        assert popups.detect(_filter_menu(), "claude").state == "unknown"

    def test_the_answerer_presses_esc_once_and_nothing_else(self):
        assert popups.detect(_CODEX_READY, "codex").state == "none"
        screens = [_filter_menu(), _filter_menu(), _CODEX_READY]
        keys: list = []
        res = popups.answer(lambda: screens.pop(0) if len(screens) > 1 else screens[0],
                            lambda key, view: keys.append(key), runtime="codex",
                            sleep=lambda _s: None, ready=lambda _s: True)
        assert res.ok and res.answered == [_FILTER_ID] and keys == ["escape"], (res, keys)

    def test_the_answerer_presses_nothing_on_a_menu_that_has_not_held_still(self):
        keys: list = []
        screens = iter([_filter_menu(_FILTER_MENUS[0]), _filter_menu(_FILTER_MENUS[1])] * 3)
        res = popups.answer(lambda: next(screens), lambda key, view: keys.append(key),
                            runtime="codex", tries=5, sleep=lambda _s: None)
        assert keys == [] and not res.ok, (res, keys)


class _FilterPane:
    """A codex pane showing the filter menu (or ``other``); Esc closes the menu, and every byte
    that reaches the pane is recorded."""

    def __init__(self, frame: str):
        self.frame, self.bytes = frame, []

    @property
    def screen(self) -> str:
        return {"MENU": _filter_menu(), "READY": _CODEX_READY, "UNKNOWN": UNKNOWN}[self.frame]

    def write(self, data: bytes) -> None:
        self.bytes.append(bytes(data))
        if self.frame == "MENU" and bytes(data) == b"\x1b":
            self.frame = "READY"


class TestDismissThroughTheRealFunnel:
    """The mid-turn Esc goes LiveDriver.dismiss_popup -> panes._press_popup_key -> the send
    funnel, which reads the screen again and lets Esc through only onto this menu."""

    @pytest.fixture
    def codex_pane(self, monkeypatch):
        from conveyor_engine import loop, panes
        from observatory import actions, holo_terminal

        def _install(frame: str):
            pane = _FilterPane(frame)
            cap = lambda _sid, lines=None, scrollback=None: pane.screen  # noqa: E731
            monkeypatch.setattr(holo_terminal, "capture", cap)
            monkeypatch.setattr(holo_terminal, "capture_checked",
                                lambda _sid, lines=None: pane.screen)
            monkeypatch.setattr(holo_terminal, "list_panes",
                                lambda: [{"pane_id": "fake-codex", "command": "codex",
                                          "alive": True}])
            monkeypatch.setattr(actions.ptyd_client, "input",
                                lambda _sid, data, **_kw: pane.write(data) or {"ok": True})
            h = panes.PaneHandle(role="AU", runtime="codex", session_id="fake-codex", cwd="/w")
            return pane, loop.LiveDriver(panes.LiveTransport(), {"AU": h})
        return _install

    def test_esc_reaches_the_menu_and_closes_it(self, codex_pane):
        pane, drv = codex_pane("MENU")
        view = popups.detect(pane.screen, "codex")
        r = drv.dismiss_popup("AU", view)
        assert r.get("ok") is not False, r
        assert pane.bytes == [b"\x1b"] and pane.frame == "READY"

    def test_esc_is_refused_when_the_screen_is_another_menu_by_now(self, codex_pane):
        pane, drv = codex_pane("UNKNOWN")
        stale = popups.detect(_filter_menu(), "codex")       # what the monitor saw a poll ago
        r = drv.dismiss_popup("AU", stale)
        assert r.get("ok") is False and pane.bytes == [], (r, pane.bytes)

    def test_esc_is_refused_when_the_menu_is_gone_by_now(self, codex_pane):
        """A person closed it and codex went back to work between the monitor's read and the
        funnel's: the declared Esc would stop the resumed turn."""
        pane, drv = codex_pane("READY")
        stale = popups.detect(_filter_menu(), "codex")
        r = drv.dismiss_popup("AU", stale)
        assert r.get("ok") is False and pane.bytes == [], (r, pane.bytes)
        assert "no longer on screen" in str(r.get("error")), r

    def test_the_send_gate_closes_it_before_a_line_goes_in(self, codex_pane):
        pane, drv = codex_pane("MENU")
        drv.nudge("AU", "continue")
        assert pane.bytes and pane.bytes[0] == b"\x1b", pane.bytes
        assert b"continue" in b"".join(pane.bytes[1:])


def _filter_turn(env_loop, rid: str, slug: str, *, back: int = 0, role: str = "CO",
                 esc: str = "closes", menu_polls=None, tail=None, done_at=None):
    """A codex role whose turn the content filter stops. The turn prompt lands, then the menu is
    drawn. ``esc``: what the driver's Esc does — ``closes`` (then the menu comes back ``back`` more
    times, after each carry-on line), ``stays`` (the key goes in, the menu stays) or ``refused``.
    ``menu_polls``: show the menu only on these polls instead. ``tail(n)``: the pane's tail per
    poll (screen movement). ``done_at``: the role hands off by itself on that poll."""
    import train_store as ts
    from test_conveyor_hold_resume import _engine
    from test_conveyor_loop import ScriptDriver, _depart, _write_card

    _write_card(ts, slug)
    _depart(env_loop, slug, rid)
    card = ts.read_card(slug)
    card["loadout"][role] = {"agent": "codex", "model": "auto", "effort": "auto"}
    ts._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
    st = {"menu": False, "nudges": [], "esc": [], "back": back, "polls": 0, "t": 1000.0}
    tail_of = tail

    class _Drv(ScriptDriver):
        def nudge(self, r, text):
            st["nudges"].append((r, text))
            if len(st["nudges"]) == 1:              # the turn prompt: then the filter stops it
                st["menu"] = menu_polls is None
                return {"ok": True, "sent": True}
            if st["back"] > 0:                      # told to carry on, and stopped again
                st["back"] -= 1
                st["menu"] = True
                return {"ok": True, "sent": True}
            return super().nudge(r, text)

        def dismiss_popup(self, r, view):
            st["esc"].append((r, view.id))
            if esc == "refused":
                return {"ok": False, "error": "refused: the pane is showing a pop-up the suite "
                                              "does not recognise"}
            if esc == "closes":
                st["menu"] = False
            return {"ok": True, "sent": True}

        def screen(self, r):
            shown = (st["polls"] in menu_polls) if menu_polls is not None else st["menu"]
            return _filter_menu() if (r == role and shown) else _CODEX_READY

        if tail_of is not None:
            def tail(self, r):
                return tail_of(st["polls"]) if r == role else ""

    class _Sensor:
        def is_done_with_turn(self, pane, now, *, settle_s=None):
            st["polls"] += 1
            st["t"] += 3.0
            _poll_capped(st["polls"])
            if done_at is not None and st["polls"] == done_at:
                drv._respond(role)
            if st["polls"] == 1:
                return (True, "IDLE")
            return (False, "IDLE") if st["menu"] else (True, "IDLE")

    script = {"CO": [("done", "implemented")], "AU": [("verdict", "PASS")]}
    drv = _Drv(rid, script)
    eng = _engine(env_loop, slug, rid, drv, sleep=lambda *_a: None, clock=lambda: st["t"])
    eng.sensor = _Sensor()
    return eng, st


class TestContentFilterMidTurn:
    """The filter's menu ends the reply it stops, so no send would ever come to clear it: the turn
    loop presses Esc, checks the menu is gone, and tells the role to carry on."""

    @pytest.mark.parametrize("role", ["CO", "AU"])
    def test_it_is_closed_with_esc_and_the_role_carries_on(self, env_loop, role):
        from conveyor_engine import runs
        rid = "2026-11-22_0951" if role == "CO" else "2026-11-22_0952"
        eng, st = _filter_turn(env_loop, rid, f"filter{role.lower()}", role=role)
        outcome, detail = eng._run_turn(role)
        assert outcome == ("handoff" if role == "CO" else "verdict"), (outcome, detail)
        assert st["esc"] == [(role, _FILTER_ID)] and len(st["nudges"]) == 2, st
        text = st["nudges"][1][1]
        assert "content filter" in text and "closed it with Esc" in text and "same chat" in text
        if role == "AU":
            assert "verdict PASS|NEEDS_FIX|FAIL" in text and "evidence you already have" in text
        else:
            assert " done " in text and "Carry on with your work" in text
            assert "verdict" not in text and "under review" not in text
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert (f"the known pop-up '{_FILTER_ID}' stopped the reply mid-turn — closed with Esc "
                f"(no row picked), the role is told to carry on (1/2 this turn)") in log_text

    def test_twice_in_one_turn_is_still_carried_on(self, env_loop):
        eng, st = _filter_turn(env_loop, "2026-11-22_0953", "filtertwice", back=1)
        outcome, detail = eng._run_turn("CO")
        assert outcome == "handoff", (outcome, detail)
        assert len(st["esc"]) == 2 and len(st["nudges"]) == 3

    def test_a_third_stop_in_one_turn_is_an_engine_error(self, env_loop):
        eng, st = _filter_turn(env_loop, "2026-11-22_0954", "filterloop", back=5)
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup", (outcome, text)
        assert "closed with Esc 2 times this turn and came back" in text and "Give feedback" in text
        assert len(st["esc"]) == 2 and len(st["nudges"]) == 3

    @pytest.mark.parametrize("esc, why", [("stays", "Esc went in but the menu is still on screen"),
                                          ("refused", "refused: the pane is showing")])
    def test_an_esc_that_does_not_close_it_is_never_logged_as_closed(self, env_loop, esc, why):
        from conveyor_engine import runs
        rid = "2026-11-22_0955" if esc == "stays" else "2026-11-22_0956"
        eng, st = _filter_turn(env_loop, rid, f"filter{esc}", esc=esc)
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "did not close it" in text and why in text, (outcome, text)
        assert len(st["esc"]) == 2 and len(st["nudges"]) == 1, "no carry-on line, ever"
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert "closed with Esc" not in log_text and "Esc did not close it" in log_text

    def test_a_menu_seen_once_gets_no_key(self, env_loop):
        eng, st = _filter_turn(env_loop, "2026-11-22_0957", "filteronce", menu_polls={3},
                               done_at=6)
        outcome, detail = eng._run_turn("CO")
        assert outcome == "handoff", (outcome, detail)
        assert st["esc"] == [] and len(st["nudges"]) == 1, st

    def test_no_key_while_the_screen_still_moves(self, env_loop, monkeypatch):
        from conveyor_engine import loop
        monkeypatch.setattr(loop, "_TAIL_LIVENESS_S", 9.0)
        moving = lambda n: f"frame {'x' * min(n, 10)}"           # noqa: E731 — moves to poll 10
        eng, st = _filter_turn(env_loop, "2026-11-22_0958", "filtermoves", tail=moving)
        presses: list = []
        orig = eng.driver.dismiss_popup
        eng.driver.dismiss_popup = lambda r, v: presses.append(st["polls"]) or orig(r, v)
        outcome, detail = eng._run_turn("CO")
        assert outcome == "handoff", (outcome, detail)
        assert presses and presses[0] >= 10 + 3, presses   # 9 s = 3 polls after the last move


class TestContentFilterOnAMovingScreen:
    def test_a_screen_that_moves_forever_gets_its_esc_at_the_cap(self, env_loop, monkeypatch):
        from conveyor_engine import loop
        monkeypatch.setattr(loop, "_POPUP_BUSY_HOLD_S", 30.0)
        moving = lambda n: f"clock {'x' * n}"                   # noqa: E731 — never stops
        eng, st = _filter_turn(env_loop, "2026-11-22_0959", "filterforever", tail=moving)
        presses: list = []
        orig = eng.driver.dismiss_popup
        eng.driver.dismiss_popup = lambda r, v: presses.append(st["polls"]) or orig(r, v)
        outcome, detail = eng._run_turn("CO")
        assert outcome == "handoff", (outcome, detail)
        assert presses and 12 <= presses[0] <= 14, presses     # 30 s after it was first seen


class TestMidTurnHoldWaitsForAQuietPane:
    """Run 2026-11-22_0002 (06:54): the mid-turn monitor stopped a codex auditor that was running
    its lock tests, on two reads 3 s apart; the auditor carried on and filed its verdict minutes
    later. The hold now waits until the pane shows no sign of work."""

    def _turn(self, env_loop, rid, slug, *, tail=lambda n: "static", busy=lambda n: False,
              status=None, pstate=lambda n: "ASKING"):
        import train_store as ts
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        _write_card(ts, slug)
        _depart(env_loop, slug, rid)
        clock = {"t": 1000.0, "polls": 0}

        class _Drv(ScriptDriver):
            def screen(self, role):
                return UNKNOWN if role == "CO" else ""

            def tail(self, role):
                return tail(clock["polls"]) if role == "CO" else ""

            def pane_busy(self, role):
                return busy(clock["polls"])

        class _Sensor:
            def is_done_with_turn(self, pane, now, *, settle_s=None):
                clock["polls"] += 1
                clock["t"] += 3.0                   # CREW_POLL_S apart
                _poll_capped(clock["polls"])
                return (True, "IDLE") if clock["polls"] == 1 else (False, pstate(clock["polls"]))

        if status is not None:
            _Sensor.status_busy = lambda self, pane: status(clock["polls"])

        eng = _engine(env_loop, slug, rid, _Drv(rid, {"CO": []}), sleep=lambda *_a: None,
                      clock=lambda: clock["t"])
        eng.sensor = _Sensor()
        return eng, clock

    def test_a_pane_whose_screen_keeps_changing_is_not_held(self, env_loop, monkeypatch):
        from conveyor_engine import loop
        monkeypatch.setattr(loop, "_TAIL_LIVENESS_S", 9.0)
        eng, clock = self._turn(env_loop, "2026-11-22_0961", "quietwait",
                                tail=lambda n: f"• Ran pytest step {'x' * min(n, 12)}")
        outcome, text = eng._run_turn("CO")
        assert outcome == "popup" and "Turn on the experimental memory sync?" in text
        assert clock["polls"] >= 12 + 3, clock      # the old monitor held on poll 3

    def test_a_moving_status_counter_defers_the_hold(self, env_loop, monkeypatch):
        from conveyor_engine import loop
        monkeypatch.setattr(loop, "_STATUS_LIVENESS_S", 9.0)
        eng, clock = self._turn(env_loop, "2026-11-22_0962", "statuswait",
                                status=lambda n: f"Working ({min(n, 12)}s)")
        outcome, _text = eng._run_turn("CO")
        assert outcome == "popup" and clock["polls"] >= 12 + 3, clock

    def test_a_screen_that_moves_forever_is_held_at_the_cap(self, env_loop, monkeypatch):
        from conveyor_engine import loop
        monkeypatch.setattr(loop, "_POPUP_BUSY_HOLD_S", 30.0)
        eng, clock = self._turn(env_loop, "2026-11-22_0963", "capwait",
                                tail=lambda n: f"clock {'x' * n}")
        outcome, _text = eng._run_turn("CO")
        assert outcome == "popup" and 12 <= clock["polls"] <= 14, clock   # 30 s after poll 2

    def test_a_busy_process_tree_is_held_once_it_goes_quiet(self, env_loop, monkeypatch):
        from conveyor_engine import loop, runs
        monkeypatch.setattr(loop, "_POPUP_BUSY_HOLD_S", 30.0)
        monkeypatch.setattr(loop, "_PROC_LIVENESS_S", 9.0)
        rid = "2026-11-22_0964"
        eng, clock = self._turn(env_loop, rid, "busywait", busy=lambda n: n <= 30)
        outcome, _text = eng._run_turn("CO")
        assert outcome == "popup", _text
        assert clock["polls"] >= 30 + 3, clock      # far past the 30 s screen cap
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert log_text.count("while its process tree works — nothing is typed into it") == 1

    def test_a_tree_that_never_goes_quiet_is_held_at_the_long_cap(self, env_loop, monkeypatch):
        from conveyor_engine import loop
        monkeypatch.setattr(loop, "_POPUP_BUSY_HOLD_S", 30.0)
        monkeypatch.setattr(loop, "_POPUP_PROC_HOLD_S", 90.0)
        eng, clock = self._turn(env_loop, "2026-11-22_0967", "busyforever", busy=lambda n: True)
        outcome, _text = eng._run_turn("CO")
        assert outcome == "popup" and 31 <= clock["polls"] <= 33, clock   # 90 s after poll 2

    def test_a_quiet_pane_is_held_on_the_second_look_as_before(self, env_loop):
        eng, clock = self._turn(env_loop, "2026-11-22_0965", "quietnow")
        outcome, _text = eng._run_turn("CO")
        assert outcome == "popup" and clock["polls"] == 3, clock

    def test_a_flickering_busy_read_does_not_hide_a_pop_up(self, env_loop):
        eng, clock = self._turn(env_loop, "2026-11-22_0966", "flicker",
                                pstate=lambda n: "PROCESSING" if n % 2 else "ASKING")
        outcome, _text = eng._run_turn("CO")
        assert outcome == "popup" and clock["polls"] <= 6, clock


class TestCodeIndexesAreNotABracketMenu:
    """The 06:54 misread itself (run 2026-11-22_0002): a codex auditor's ``ps`` output showed a
    test helper's ``sys.argv[1] … sys.argv[2] … sys.argv[3]``, and three INDEXES near the bottom
    of the screen read as a bracket menu. The fixture uses a sample helper command."""

    SCREEN = (_FIX / "popups" / "codex_0.171.0_midturn_argv_indexes.txt").read_text(
        encoding="utf-8")

    def test_the_06_54_screen_shows_no_pop_up(self):
        assert popups.detect(self.SCREEN, "codex").state == "none"

    def test_the_old_pattern_read_it_as_a_menu(self, monkeypatch):
        import re
        monkeypatch.setattr(popups, "BRACKET_ITEM_RE",
                            re.compile(r"\[(\d)\]\s*([^\[\]]*?)\s*(?=\[\d\]|$)"))
        v = popups.detect(self.SCREEN, "codex")
        assert v.state == "unknown" and v.excerpt.startswith("└ Ran 3 tests in 0.315s"), v

    @pytest.mark.parametrize("line", ["x = a[1] + b[2]", "head[0] + direction[0]) % h",
                                      "pathlib.Path(sys.argv[1]).touch() sys.argv[2]",
                                      "[[1], [2]]", "items[0] if x else items[1] or y",
                                      # the known limit: drawn exactly like indexing
                                      "[1]Good[2]Fine"])
    def test_indexes_are_no_items(self, line):
        assert popups.BRACKET_ITEM_RE.findall(line) == []

    @pytest.mark.parametrize("line, items", [
        ("[1] Good  [2] Fine  [3] Bad  [0] Skip", ["1", "2", "3", "0"]),
        ("  │ [1] Yes [2] No", ["1", "2"]),
        ("[1]Good [2]Fine", ["1", "2"]),
        ("Rate it:[1] Good [2] Bad", ["1", "2"]),
        ("[1] Yes/[2] No", ["1", "2"]),
    ])
    def test_real_bracket_menus_still_are(self, line, items):
        assert [d for d, _l in popups.BRACKET_ITEM_RE.findall(line)] == items


# ============================================ codex 0.171.0 / 0.172.0: approaching rate limits
_RATE_LIMIT_FIXTURE = _FIX / "popups" / "codex_0.171.0_rate_limit_model_switch.txt"
_RATE_LIMIT_ID = "codex-rate-limit-model-switch"
_CODEX_WEEKLY_READY = (
    "  All 112 unit tests and 127 integration tests passed.\n\n"
    "                               ⚠ weekly limit: only 1% left · resets at 13:32 on 27 Nov\n\n"
    "› \n\n"
    "  GPT-6.2-Sol xhigh · /home/user/project\n"
    "  ? for shortcuts\n"
)


def _rate_limit_menu() -> str:
    return _RATE_LIMIT_FIXTURE.read_text(encoding="utf-8")


class TestCodexRateLimitModelSwitch:
    """codex 0.171.0 (run 2026-11-26_0001) and 0.172.0 (run 2026-11-27_0001) draw an
    'Approaching rate limits' menu when a turn ends: row 1 switches away from the loadout model,
    row 2 keeps the current model without changing settings, row 3 hides future reminders."""

    def test_fixture_is_scrubbed(self):
        text = _rate_limit_menu()
        assert "/Users/" not in text
        assert "@" not in text

    def test_the_real_screen_is_known_targeting_row_2_keep_current_model(self):
        v = popups.detect(_rate_limit_menu(), "codex")
        assert (v.state, v.id, v.entry.kind) == ("known", _RATE_LIMIT_ID, popups.DECLINE_UPSELL)
        assert v.entry.changes_settings is True
        assert v.cursor == 0
        assert v.target == 1
        assert v.rows[v.target] == "keep current model"
        assert "never show again" not in v.rows[v.target]

    def test_without_the_entry_the_screen_is_unknown(self, monkeypatch):
        monkeypatch.setattr(popups, "CATALOGUE",
                            tuple(p for p in popups.CATALOGUE if p.id != _RATE_LIMIT_ID))
        assert popups.detect(_rate_limit_menu(), "codex").state == "unknown"

    def test_another_suggested_model_still_reads_known(self):
        alt = _rate_limit_menu().replace("gpt-6-luna", "gpt-7-mini")
        v = popups.detect(alt, "codex")
        assert (v.state, v.id, v.cursor, v.target) == ("known", _RATE_LIMIT_ID, 0, 1)
        assert v.rows[0].startswith("switch to gpt-7-mini")
        assert v.rows[v.target] == "keep current model"

    def test_unnumbered_variant_accepts_any_switch_to_model_row(self):
        unnumbered = (
            "  Approaching rate limits\n"
            "  Switch to gpt-7-mini for lower credit usage?\n\n"
            "› Switch to gpt-7-mini                   Fast and affordable model for easier tasks.\n"
            "  Keep current model\n"
            "  Keep current model (never show again)  Hide future rate limit reminders\n\n"
            "  enter select · esc back\n"
        )
        v = popups.detect(unnumbered, "codex")
        assert (v.state, v.id, v.cursor, v.target) == ("known", _RATE_LIMIT_ID, 0, 1)
        assert v.rows[v.target] == "keep current model"

    @pytest.mark.parametrize("label, screen", [
        ("reordered rows 2 and 3 (never-show-again in row 2, keep in row 3)", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  2. Keep current model (never show again)  Hide future rate limit reminders about switching models\n"
            "  3. Keep current model\n\n"
            "  enter select · esc back\n"
        )),
        ("reordered rows 1 and 2 (keep in row 1, switch in row 2)", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 1. Keep current model\n"
            "  2. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  3. Keep current model (never show again)  Hide future rate limit reminders about switching models\n\n"
            "  enter select · esc back\n"
        )),
        ("partial menu with lone numbered row 2 only", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 2. Keep current model\n\n"
            "  enter select · esc back\n"
        )),
        ("incomplete 2-row menu missing row 3", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  2. Keep current model\n\n"
            "  enter select · esc back\n"
        )),
        ("without Keep current model row", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  2. Upgrade plan\n\n"
            "  enter select · esc back\n"
        )),
        ("only the never-show-again row", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  2. Keep current model (never show again)  Hide future rate limit reminders about switching models\n\n"
            "  enter select · esc back\n"
        )),
        ("only a reworded persistent keep row", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  2. Keep current model (don't ask again)\n\n"
            "  enter select · esc back\n"
        )),
        ("spaced persistent suffix on row 3 when row 2 is unrelated", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "  1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  2. Upgrade plan\n"
            "› 3. Keep current model  (never show again)  Hide future rate limit reminders\n\n"
            "  enter select · esc back\n"
        )),
        ("wrapped persistent suffix on the next line", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "  1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "› 2. Keep current model\n"
            "     (never show again)  Hide future rate limit reminders\n\n"
            "  enter select · esc back\n"
        )),
        ("unrelated menu appended below an old rate-limit warning", (
            _rate_limit_menu() + "\n\n"
            "  Unrelated model preference\n\n"
            "› 1. Switch to fast\n"
            "  2. Keep current model\n"
            "  3. Reset preferences\n\n"
            "  enter select · esc back\n"
        )),
        ("two cursor markers (stale row 2 + live row 3)", (
            _rate_limit_menu()
            .replace("› 1. Switch", "  1. Switch")
            .replace("  2. Keep current model\n", "› 2. Keep current model\n")
            .replace("  3. Keep current model (never show again)",
                     "› 3. Keep current model (never show again)")
        )),
        ("bare extra option inserted between rows 1 and 2", (
            _rate_limit_menu().replace(
                "  2. Keep current model\n",
                "  Use fallback tier\n  2. Keep current model\n",
            )
        )),
        ("unknown bare chooser ending in a second footer below old rate-limit menu on row 2", (
            _rate_limit_menu()
            .replace("› 1. Switch", "  1. Switch")
            .replace("  2. Keep current model\n", "› 2. Keep current model\n")
            + "\nSelect retention mode\n"
              "  Enable permanent sync\n"
              "  Keep local data\n"
              "  enter select · esc back\n"
        )),
        ("different question wording", (
            "  Approaching rate limits\n"
            "  Enable automatic fallback to a cheaper model?\n\n"
            "› 1. Switch to gpt-6-luna\n"
            "  2. Keep current model\n\n"
            "  enter select · esc back\n"
        )),
    ])
    def test_look_alikes_read_unknown_and_refuse_keys(self, label, screen):
        v = popups.detect(screen, "codex")
        assert v.state == "unknown" and v.id == "", (label, v)
        assert popups.automated_send_refusal(v, keys=("Down", "Enter")), label
        assert popups.automated_send_refusal(v, keys=("Enter",)), label

    def test_it_is_a_codex_entry_only(self):
        assert popups.detect(_rate_limit_menu(), "claude").state == "unknown"

    def test_quoted_above_an_idle_codex_prompt_is_none(self):
        assert popups.detect(_rate_limit_menu() + "\n" + _CODEX_READY, "codex").state == "none"

    def test_funnel_allows_row_2_only_and_never_row_1_or_row_3(self):
        v = popups.detect(_rate_limit_menu(), "codex")
        assert popups.automated_send_refusal(v, keys=("Enter",)), "row 1 switches model"
        assert popups.automated_send_refusal(v, keys=("Down", "Down", "Enter")), "row 3 hides reminders"
        assert popups.automated_send_refusal(v, keys=("Down", "Enter")) == ""
        assert popups.automated_send_refusal(v, keys=("Down",)) == ""
        assert popups.automated_send_refusal(v, keys=("Escape",))
        assert popups.automated_send_refusal(v, text="2")
        assert popups.automated_send_refusal(v, text="continue")
        # cursor already sitting on row 3: Enter must be refused, Up+Enter to row 2 allowed
        on_row3 = (_rate_limit_menu()
                   .replace("› 1. Switch", "  1. Switch")
                   .replace("  3. Keep current model (never show again)",
                            "› 3. Keep current model (never show again)"))
        v3 = popups.detect(on_row3, "codex")
        assert (v3.cursor, v3.target) == (2, 1)
        assert popups.automated_send_refusal(v3, keys=("Enter",)), "must never confirm row 3"
        assert popups.automated_send_refusal(v3, keys=("Up", "Enter")) == ""

    def test_declared_key_is_refused_when_menu_is_no_longer_on_screen(self):
        """Run 2026-11-27_0001 (09:14): if the menu vanished before the key goes in, zero keys
        reach the idle/resumed pane."""
        idle = popups.detect(_CODEX_WEEKLY_READY, "codex")
        assert idle.state == "none"
        for keys in (("Down",), ("Enter",), ("Up",)):
            refusal = popups.automated_send_refusal(idle, keys=keys, answering=_RATE_LIMIT_ID)
            assert "no longer on screen" in refusal, (keys, refusal)

    @pytest.mark.parametrize("screen, want", [
        (_CODEX_WEEKLY_READY, "weekly limit: only 1% left · resets at 13:32 on 27 Nov"),
        ((_FIX / "popups" / "codex_0.169.0_probe_after_notice.txt").read_text(encoding="utf-8"),
         "weekly limit: 18% left · /status"),
        (_CODEX_READY, ""),
    ])
    def test_weekly_limit_notice_extraction(self, screen, want):
        assert popups.weekly_limit_notice(screen) == want


class _RateLimitCodexPane:
    """Scripted codex pane showing 'Approaching rate limits'; Down/Up moves › across the 3 rows,
    Enter selects the row under › and transitions to READY (with optional weekly-limit notice)."""

    def __init__(self, start_row: int = 0, *, after_screen: str = _CODEX_WEEKLY_READY,
                 show_menu: bool = True, menu_prefix: str = ""):
        self.row = start_row
        self.showing = show_menu
        self.after_screen = after_screen
        self.menu_prefix = menu_prefix
        self.picked: list = []
        self.bytes: list = []
        self.composer = ""
        self.submitted: list = []

    @property
    def screen(self) -> str:
        if not self.showing:
            # codex ECHOES each message it took above its box (what a delivery check looks for)
            echoes = "".join(f"› {m}\n\n" for m in self.submitted)
            return echoes + self.after_screen.replace("› \n", f"› {self.composer}\n")
        lines = _rate_limit_menu().splitlines()
        row_idx = [i for i, ln in enumerate(lines) if ln.lstrip("› ").startswith(("1.", "2.", "3."))]
        for k, i in enumerate(row_idx):
            lines[i] = ("› " if k == self.row else "  ") + lines[i][2:]
        return self.menu_prefix + "\n".join(lines) + "\n"

    def write(self, data: bytes) -> None:
        raw = bytes(data)
        self.bytes.append(raw)
        if self.showing:
            if raw == b"\x1b[B":
                self.row = min(2, self.row + 1)
            elif raw == b"\x1b[A":
                self.row = max(0, self.row - 1)
            elif raw == b"\r":
                self.picked.append(self.row + 1)
                self.showing = False
            return
        if raw == b"\x15":
            self.composer = ""
        elif raw == b"\r":
            if self.composer:
                self.submitted.append(self.composer)
            self.composer = ""
        elif not raw.startswith(b"\x1b"):
            self.composer += raw.decode("utf-8", "replace")


class TestRateLimitGatesAndMidTurn:
    """Boot gate, send gate, funnel race safety, run log line, and mid-turn answering."""

    @pytest.fixture
    def rate_pane(self, monkeypatch):
        from conveyor_engine import loop, panes
        from observatory import actions, holo_terminal

        def _install(*, start_row: int = 0, after_screen: str = _CODEX_WEEKLY_READY,
                     show_menu: bool = True, menu_prefix: str = ""):
            pane = _RateLimitCodexPane(start_row=start_row, after_screen=after_screen,
                                       show_menu=show_menu, menu_prefix=menu_prefix)
            sid = "fake-codex-rl"
            cap = lambda _sid, lines=None, scrollback=None: pane.screen  # noqa: E731
            monkeypatch.setattr(holo_terminal, "capture", cap)
            monkeypatch.setattr(holo_terminal, "capture_checked",
                                lambda _sid, lines=None: pane.screen)
            monkeypatch.setattr(holo_terminal, "list_panes",
                                lambda: [{"pane_id": sid, "command": "codex", "alive": True}])
            monkeypatch.setattr(actions.ptyd_client, "input",
                                lambda _sid, data, **_kw: pane.write(data) or {"ok": True})
            monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)

            class _PS:
                def update(self, _sid, _t):
                    return "ASKING" if pane.showing else "IDLE"

                def state_since(self, _sid):
                    return 0.0
            monkeypatch.setattr(holo_terminal, "PaneState", _PS)
            handle = panes.PaneHandle(role="AU", runtime="codex", session_id=sid, cwd="/w")
            transport = panes.LiveTransport()
            return pane, handle, transport, loop.LiveDriver(transport, {"AU": handle})
        return _install

    @pytest.mark.parametrize("start_row, move_byte", [(0, b"\x1b[B"), (2, b"\x1b[A")])
    def test_send_gate_picks_row_2_never_row_1_or_row_3_and_delivers_turn(
            self, rate_pane, start_row, move_byte):
        pane, handle, transport, _drv = rate_pane(start_row=start_row)
        r = transport.send(handle, "Your turn: audit rework #1", kind="turn")
        assert r["ok"] is True, r
        assert pane.picked == [2], f"must pick row 2 only, got {pane.picked}"
        assert pane.bytes[:2] == [move_byte, b"\r"]
        assert r.get("popups_answered") == [_RATE_LIMIT_ID]
        assert "weekly limit: only 1% left · resets at 13:32 on 27 Nov" in r.get("popup_screen", "")
        assert pane.submitted == ["Your turn: audit rework #1"]

    def test_boot_gate_answers_row_2_and_reaches_ready(self, rate_pane):
        pane, handle, transport, _drv = rate_pane(start_row=0)
        assert transport.wait_ready(handle, timeout=5.0) is True
        assert pane.picked == [2]
        assert transport.popup_blocked(handle) is None
        ans = transport.pop_answered(handle.session_id)
        assert ans is not None and ans["answered"] == [_RATE_LIMIT_ID]
        assert "weekly limit: only 1% left · resets at 13:32 on 27 Nov" in ans["screen"]

    @pytest.mark.parametrize("label, bad_screen", [
        ("reordered rows 2 and 3 (never-show-again in row 2, keep in row 3)", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  2. Keep current model (never show again)  Hide future rate limit reminders about switching models\n"
            "  3. Keep current model\n\n"
            "  enter select · esc back\n"
        )),
        ("reordered rows 1 and 2 (keep in row 1, switch in row 2)", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 1. Keep current model\n"
            "  2. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  3. Keep current model (never show again)  Hide future rate limit reminders about switching models\n\n"
            "  enter select · esc back\n"
        )),
        ("partial menu with lone numbered row 2 only", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 2. Keep current model\n\n"
            "  enter select · esc back\n"
        )),
        ("incomplete 2-row menu missing row 3", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  2. Keep current model\n\n"
            "  enter select · esc back\n"
        )),
        ("spaced row 3 suffix with cursor on row 3", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "  1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "  2. Upgrade plan\n"
            "› 3. Keep current model  (never show again)  Hide future rate limit reminders\n\n"
            "  enter select · esc back\n"
        )),
        ("wrapped persistent suffix with cursor on row 2", (
            "  Approaching rate limits\n"
            "  Switch to gpt-6-luna for lower credit usage?\n\n"
            "  1. Switch to gpt-6-luna                   Fast and affordable model for easier tasks.\n"
            "› 2. Keep current model\n"
            "     (never show again)  Hide future rate limit reminders\n\n"
            "  enter select · esc back\n"
        )),
        ("unrelated menu appended below an old warning", (
            _rate_limit_menu() + "\n\n"
            "  Unrelated model preference\n\n"
            "› 1. Switch to fast\n"
            "  2. Keep current model\n"
            "  3. Reset preferences\n\n"
            "  enter select · esc back\n"
        )),
        ("two cursor markers (stale row 2 + live row 3)", (
            _rate_limit_menu()
            .replace("› 1. Switch", "  1. Switch")
            .replace("  2. Keep current model\n", "› 2. Keep current model\n")
            .replace("  3. Keep current model (never show again)",
                     "› 3. Keep current model (never show again)")
        )),
        ("bare extra option inserted between rows 1 and 2", (
            _rate_limit_menu().replace(
                "  2. Keep current model\n",
                "  Use fallback tier\n  2. Keep current model\n",
            )
        )),
        ("unknown bare chooser ending in a second footer below old rate-limit menu on row 2", (
            _rate_limit_menu()
            .replace("› 1. Switch", "  1. Switch")
            .replace("  2. Keep current model\n", "› 2. Keep current model\n")
            + "\nSelect retention mode\n"
              "  Enable permanent sync\n"
              "  Keep local data\n"
              "  enter select · esc back\n"
        )),
    ])
    def test_send_gate_sends_zero_bytes_into_look_alikes(self, monkeypatch, label, bad_screen):
        from conveyor_engine import panes
        from observatory import actions, holo_terminal

        sent_bytes: list = []
        sid = "fake-codex-bad"
        monkeypatch.setattr(holo_terminal, "capture", lambda _sid, lines=None, scrollback=None: bad_screen)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda _sid, lines=None: bad_screen)
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": sid, "command": "codex", "alive": True}])
        monkeypatch.setattr(actions.ptyd_client, "input",
                            lambda _sid, data, **_kw: sent_bytes.append(bytes(data)) or {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        handle = panes.PaneHandle(role="AU", runtime="codex", session_id=sid, cwd="/w")
        r = panes.LiveTransport().send(handle, "Your turn: continue", kind="turn")
        assert r["ok"] is False and r["popup"]["state"] == "unknown", (label, r)
        assert sent_bytes == [], (label, sent_bytes)

    def test_live_driver_answer_popup_does_nothing_when_menu_already_gone(self, rate_pane):
        pane, _handle, _transport, drv = rate_pane(show_menu=False)
        stale = popups.detect(_rate_limit_menu(), "codex")
        r = drv.answer_popup("AU", stale)
        assert r["ok"] is True and r["answered"] == []
        assert pane.bytes == [] and pane.picked == []

    def test_live_driver_answer_popup_sends_zero_bytes_when_replaced_by_content_filter(
            self, monkeypatch):
        """Audit rework #1: if the rate-limit menu was replaced by codex's content-filter menu,
        answer_popup must NOT press Esc or bypass the content filter's dedicated mid-turn handler."""
        from conveyor_engine import loop, panes
        from observatory import actions, holo_terminal

        sent_bytes: list = []
        sid = "fake-codex-swap"
        screen = _filter_menu()
        monkeypatch.setattr(holo_terminal, "capture", lambda _sid, lines=None, scrollback=None: screen)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda _sid, lines=None: screen)
        monkeypatch.setattr(holo_terminal, "list_panes",
                            lambda: [{"pane_id": sid, "command": "codex", "alive": True}])
        monkeypatch.setattr(actions.ptyd_client, "input",
                            lambda _sid, data, **_kw: sent_bytes.append(bytes(data)) or {"ok": True})
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        handle = panes.PaneHandle(role="AU", runtime="codex", session_id=sid, cwd="/w")
        drv = loop.LiveDriver(panes.LiveTransport(), {"AU": handle})
        stale = popups.detect(_rate_limit_menu(), "codex")
        r = drv.answer_popup("AU", stale)
        assert r["ok"] is True and r["answered"] == [] and r.get("replaced") is True, r
        assert sent_bytes == [], f"must send zero bytes into replacement menu: {sent_bytes}"

    def test_midturn_policy_is_scoped_and_ignores_unrelated_decline_upsell(self, env_loop):
        import train_store as ts
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        rid = "2026-11-27_0907"
        _write_card(ts, "rl-scope")
        _depart(env_loop, "rl-scope", rid)

        class _Drv(ScriptDriver):
            def screen(self, role):
                return UPSELL

        eng = _engine(env_loop, "rl-scope", rid, _Drv(rid, {}), sleep=lambda *_a: None)
        eng.card["loadout"]["CO"] = {"agent": "claude", "model": "opus", "effort": "high"}
        assert eng._blocking_popup("CO") is None

    def test_initial_co_departure_and_lazy_spawn_both_log_boot_rate_limit(
            self, tmp_path, monkeypatch, rate_pane):
        """Audit rework #1: initial CO boot in departure.depart_and_run AND lazy-spawn boot in
        ConveyorLoop._spawn_and_brief both drain boot answers and write the rate-limit log line."""
        import importlib
        import train_store as ts
        from conveyor_engine import departure, loop, panes, preflight, runs, transitions, workspace

        monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
        monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "runs"))
        monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE", str(tmp_path / "slot.json"))
        (tmp_path / "train").mkdir()
        (tmp_path / "train" / "agent_config.json").write_text(
            (pathlib.Path(__file__).resolve().parents[1] / "train" / "agent_config.json")
            .read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        importlib.reload(ts)
        ts._cards_dir().mkdir(parents=True, exist_ok=True)
        card = {
            "slug": "rl-boot", "title": "rl-boot", "status": "on_rails", "sealed": True,
            "repo_path": str(tmp_path), "order": 0, "spec": "x",
            "loadout": {
                "CO": {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"},
                "AU": {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"},
                "SU": {"agent": "claude", "model": "opus", "effort": "high"},
            },
        }
        ts._card_file("rl-boot").write_text(json.dumps(card), encoding="utf-8")
        monkeypatch.setattr(preflight, "check_departure",
                            lambda *_a, **_k: preflight.PreflightResult(runtime="codex", state="clean"))
        wt = tmp_path / "wt"
        wt.mkdir()
        monkeypatch.setattr(workspace, "prepare", lambda *_a, **_k: workspace.WorkspacePlan(
            path=str(wt), branch="train/x", is_worktree=True, repo_root=str(tmp_path), base_ref="HEAD"))
        monkeypatch.setattr(transitions, "depart", lambda *a, **k: None)

        pane_co, handle_co, _t_co, _d_co = rate_pane(start_row=0)
        handle_co = panes.PaneHandle(role="CO", runtime="codex", session_id=handle_co.session_id,
                                     cwd=str(wt))
        orig_live = panes.LiveTransport

        class _BootTransport(orig_live):
            def spawn(self, *, role, runtime, cwd, extra_args=None):
                return handle_co

            def send(self, handle, text, *, kind="brief", effort=None):
                return {"ok": True, "sent": True}

        monkeypatch.setattr(panes, "LiveTransport", _BootTransport)
        monkeypatch.setattr(loop.ConveyorLoop, "run", lambda self: loop.SHIPPED)
        rid = runs.new_run_id()
        status, got_rid = departure.depart_and_run(ts.read_card("rl-boot"), run_id=rid, lane=1)
        assert status == loop.SHIPPED and got_rid == rid
        assert pane_co.picked == [2]
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the CO pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 1% left · resets at 13:32 on 27 Nov"
                in log_text)

        # Now verify lazy-spawn path in ConveyorLoop._spawn_and_brief for AU
        pane_au, handle_au, _t_au, _d_au = rate_pane(start_row=0)
        handle_au = panes.PaneHandle(role="AU", runtime="codex", session_id=handle_au.session_id,
                                     cwd=str(wt))

        class _AuTransport(orig_live):
            def spawn(self, *, role, runtime, cwd, extra_args=None):
                return handle_au

            def send(self, handle, text, *, kind="brief", effort=None):
                return {"ok": True, "sent": True}

        ctx = loop.RunContext(run_id=rid, run_dir=str(runs.run_dir(rid)), workspace=str(wt),
                              branch="train/x", repo_root=str(tmp_path), card_slug="rl-boot")
        eng = loop.ConveyorLoop(card=card, ctx=ctx, driver=object(), transport=_AuTransport())
        h = eng._spawn_and_brief("AU", lambda *_a: "BRIEF")
        assert h == handle_au and pane_au.picked == [2]
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 1% left · resets at 13:32 on 27 Nov"
                in log_text)

    def test_send_gate_logs_rate_limit_and_weekly_notice_on_au_turn(self, env_loop, rate_pane):
        import train_store as ts
        from conveyor_engine import runs
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        rid = "2026-11-27_0901"
        _write_card(ts, "rl-sendgate")
        _depart(env_loop, "rl-sendgate", rid)
        card = ts.read_card("rl-sendgate")
        card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        ts._card_file("rl-sendgate").write_text(json.dumps(card), encoding="utf-8")

        pane, handle, transport, _drv = rate_pane(start_row=0)

        class _Drv(ScriptDriver):
            def nudge(self, role, text):
                if role == "AU":
                    res = transport.send(handle, text, kind="turn")
                    self._respond("AU")
                    return res
                return super().nudge(role, text)

        drv = _Drv(rid, {"AU": [("verdict", "PASS")]})
        eng = _engine(env_loop, "rl-sendgate", rid, drv, sleep=lambda *_a: None)
        eng.card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        outcome, payload = eng._run_turn("AU")
        assert outcome == "verdict" and payload[0] == "PASS"
        assert pane.picked == [2]
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 1% left · resets at 13:32 on 27 Nov") in log_text

    def _midturn_setup(self, env_loop, rid: str, slug: str, *, role: str = "AU",
                       after_screen: str = _CODEX_WEEKLY_READY, tail=None, busy=None,
                       status=None, menu_polls=None, done_at=None, log_progress_first=False):
        import train_store as ts
        from conveyor_engine import runs
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        _write_card(ts, slug)
        _depart(env_loop, slug, rid)
        card = ts.read_card(slug)
        card["loadout"][role] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        ts._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
        st = {"menu": False, "answered": [], "nudges": [], "polls": 0, "t": 1000.0}
        tail_of, busy_of = tail, busy

        class _Drv(ScriptDriver):
            def nudge(self, r, text):
                st["nudges"].append((r, text))
                if len(st["nudges"]) == 1:
                    st["menu"] = menu_polls is None
                    if log_progress_first:
                        runs.append_log(rid, runs.ROLE_TOKEN[role].capitalize(),
                                        runs.ROLE_TOKEN[role], "still checking")
                    return {"ok": True, "sent": True}
                return super().nudge(r, text)

            def answer_popup(self, r, view):
                st["answered"].append((r, view.id, st["polls"]))
                if not st["menu"]:
                    return {"ok": True, "answered": [], "screen": after_screen}
                st["menu"] = False
                return {"ok": True, "answered": [view.id], "screen": after_screen}

            def screen(self, r):
                shown = (st["polls"] in menu_polls) if menu_polls is not None else st["menu"]
                return _rate_limit_menu() if (r == role and shown) else after_screen

            if tail_of is not None:
                def tail(self, r):
                    return tail_of(st["polls"]) if r == role else ""

            if busy_of is not None:
                def pane_busy(self, r):
                    return busy_of(st["polls"]) if r == role else False

        class _Sensor:
            def is_done_with_turn(self, pane, now, *, settle_s=None):
                st["polls"] += 1
                st["t"] += 3.0
                _poll_capped(st["polls"])
                if done_at is not None and st["polls"] == done_at:
                    drv._respond(role)
                if st["polls"] == 1:
                    return (True, "IDLE")
                return (False, "ASKING") if st["menu"] else (True, "IDLE")

        if status is not None:
            _Sensor.status_busy = lambda self, pane: status(st["polls"])

        drv = _Drv(rid, {"CO": [("done", "v1")], "AU": [("verdict", "PASS")]})
        eng = _engine(env_loop, slug, rid, drv, sleep=lambda *_a: None, clock=lambda: st["t"])
        eng.card["loadout"][role] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        eng.sensor = _Sensor()
        return eng, st

    @pytest.mark.parametrize("role", ["AU", "CO"])
    def test_midturn_turn_ending_on_rate_limit_popup_is_answered_and_logged(
            self, env_loop, role):
        from conveyor_engine import runs
        rid = "2026-11-27_0902" if role == "AU" else "2026-11-27_0903"
        eng, st = self._midturn_setup(env_loop, rid, f"rlmid{role.lower()}", role=role,
                                      log_progress_first=True)
        outcome, detail = eng._run_turn(role)
        assert outcome == ("verdict" if role == "AU" else "handoff"), (outcome, detail)
        assert len(st["answered"]) == 1 and st["answered"][0][:2] == (role, _RATE_LIMIT_ID)
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert (f"codex warned of approaching rate limits on the {role} pane; kept the current "
                f"model (gpt-6.2-sol xhigh) — weekly limit: only 1% left · resets at 13:32 on 27 Nov"
                in log_text)

    def test_midturn_without_weekly_notice_still_logs_loadout_model(self, env_loop):
        from conveyor_engine import runs
        rid = "2026-11-27_0904"
        eng, st = self._midturn_setup(env_loop, rid, "rlmidnonotice", role="AU",
                                      after_screen=_CODEX_READY, log_progress_first=True)
        outcome, _detail = eng._run_turn("AU")
        assert outcome == "verdict"
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the AU pane; "
                "kept the current model (gpt-6.2-sol xhigh)\n") in log_text

    def test_midturn_never_answers_while_screen_or_process_tree_is_still_working(
            self, env_loop, monkeypatch):
        """Audit rework #1: even past _POPUP_PROC_HOLD_S / _POPUP_BUSY_HOLD_S, active liveness
        must NEVER authorize keys; the answer fires only after the pane goes quiet."""
        from conveyor_engine import loop
        monkeypatch.setattr(loop, "_TAIL_LIVENESS_S", 9.0)
        monkeypatch.setattr(loop, "_PROC_LIVENESS_S", 9.0)
        monkeypatch.setattr(loop, "_POPUP_BUSY_HOLD_S", 6.0)
        monkeypatch.setattr(loop, "_POPUP_PROC_HOLD_S", 9.0)
        eng, st = self._midturn_setup(
            env_loop, "2026-11-27_0905", "rlmidbusy", role="CO",
            tail=lambda n: f"working {'x' * min(n, 8)}",
            busy=lambda n: n <= 10,
            log_progress_first=True,
        )
        outcome, detail = eng._run_turn("CO")
        assert outcome == "handoff", (outcome, detail)
        assert len(st["answered"]) == 1 and st["answered"][0][2] >= 10 + 3, st["answered"]

    def test_midturn_menu_seen_once_gets_no_key(self, env_loop):
        from conveyor_engine import runs
        rid = "2026-11-27_0906"
        eng, st = self._midturn_setup(env_loop, rid, "rlmidonce", role="CO",
                                      menu_polls={3}, done_at=6)
        outcome, detail = eng._run_turn("CO")
        assert outcome == "handoff", (outcome, detail)
        assert st["answered"] == []
        assert "approaching rate limits" not in runs.log_path(rid).read_text(encoding="utf-8")

    def test_send_gate_preserves_pre_answer_weekly_notice_when_redraw_clears_it(
            self, env_loop, rate_pane):
        """Pre-answer weekly-limit notice above the rate-limit menu is kept as a fallback if the
        post-answer redraw clears it, while a fresh post-answer notice still takes precedence."""
        import train_store as ts
        from conveyor_engine import runs
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        pre_notice = "  ⚠ weekly limit: only 3% left · resets at 13:32 on 27 Nov\n\n"
        pane, handle, transport, _drv = rate_pane(
            start_row=0, after_screen=_CODEX_READY, menu_prefix=pre_notice)

        rid = "2026-11-27_0908"
        _write_card(ts, "rl-prenotice-gate")
        _depart(env_loop, "rl-prenotice-gate", rid)
        card = ts.read_card("rl-prenotice-gate")
        card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        ts._card_file("rl-prenotice-gate").write_text(json.dumps(card), encoding="utf-8")

        class _Drv(ScriptDriver):
            def nudge(self, role, text):
                if role == "AU":
                    res = transport.send(handle, text, kind="turn")
                    self._respond("AU")
                    return res
                return super().nudge(role, text)

        eng = _engine(env_loop, "rl-prenotice-gate", rid, _Drv(rid, {"AU": [("verdict", "PASS")]}),
                      sleep=lambda *_a: None)
        eng.card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        outcome, payload = eng._run_turn("AU")
        assert outcome == "verdict" and payload[0] == "PASS"
        assert pane.picked == [2]
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 3% left · resets at 13:32 on 27 Nov"
                in log_text)

        # Fresh post-answer notice wins over an older pre-answer notice.
        pane2, handle2, transport2, _drv2 = rate_pane(
            start_row=0, after_screen=_CODEX_WEEKLY_READY, menu_prefix=pre_notice)
        r2 = transport2.send(handle2, "Your turn: continue", kind="turn")
        assert r2["ok"] is True and pane2.picked == [2]
        from conveyor_engine import loop
        line = loop.rate_limit_popup_log_line(
            "AU", card, r2.get("popups_answered"),
            str(r2.get("popup_screen") or ""), pre_screen=str(r2.get("popup_pre_screen") or ""))
        assert "weekly limit: only 1% left · resets at 13:32 on 27 Nov" in line
        assert "only 3% left" not in line

    def test_midturn_preserves_pre_answer_weekly_notice_when_redraw_clears_it(
            self, env_loop, rate_pane):
        """Mid-turn LiveDriver.answer_popup + ConveyorLoop._run_turn preserve a verified pre-answer
        weekly-limit notice when the post-answer screen no longer displays it."""
        import train_store as ts
        from conveyor_engine import runs
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        pre_notice = "  ⚠ weekly limit: only 2% left · resets at 13:32 on 27 Nov\n\n"
        pane, _handle, _transport, live_drv = rate_pane(
            start_row=0, after_screen=_CODEX_READY, menu_prefix=pre_notice)

        rid = "2026-11-27_0909"
        _write_card(ts, "rl-prenotice-mid")
        _depart(env_loop, "rl-prenotice-mid", rid)
        card = ts.read_card("rl-prenotice-mid")
        card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        ts._card_file("rl-prenotice-mid").write_text(json.dumps(card), encoding="utf-8")
        st = {"polls": 0, "t": 1000.0, "nudges": 0}

        class _Drv(ScriptDriver):
            def nudge(self, r, text):
                st["nudges"] += 1
                if st["nudges"] == 1:
                    runs.append_log(rid, "Auditor", "auditor", "still checking")
                    return {"ok": True, "sent": True}
                return super().nudge(r, text)

            def screen(self, r):
                return pane.screen if r == "AU" else ""

            def answer_popup(self, r, view):
                return live_drv.answer_popup(r, view)

        class _Sensor:
            def is_done_with_turn(self, _pane, _now, *, settle_s=None):
                st["polls"] += 1
                st["t"] += 3.0
                _poll_capped(st["polls"])
                if st["polls"] == 1:
                    return (True, "IDLE")
                return (False, "ASKING") if pane.showing else (True, "IDLE")

        drv = _Drv(rid, {"AU": [("verdict", "PASS")]})
        eng = _engine(env_loop, "rl-prenotice-mid", rid, drv, sleep=lambda *_a: None,
                      clock=lambda: st["t"])
        eng.card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        eng.sensor = _Sensor()
        outcome, detail = eng._run_turn("AU")
        assert outcome == "verdict" and detail[0] == "PASS"
        assert pane.picked == [2]
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 2% left · resets at 13:32 on 27 Nov"
                in log_text)

    def test_operator_stop_and_coder_switch_log_rate_limit_warning_and_notice(
            self, env_loop, monkeypatch, rate_pane):
        """Operator STOP (/api/train/stop -> stop_run_panes) and coder-switch retirement
        (ConveyorLoop._retire_coder1 -> stop_run_panes) both log the quota warning with seat
        loadout and weekly-limit notice (including pre-answer fallback) when their send gate
        answers the rate-limit menu."""
        import app as appmod
        import train_store as ts
        from conveyor_engine import panes, runlock, runs
        from starlette.testclient import TestClient
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        # 1) Operator STOP via POST /api/train/stop on an AU codex pane with pre-answer notice only
        pre_notice = "  ⚠ weekly limit: only 4% left · resets at 13:32 on 27 Nov\n\n"
        pane_stop, handle_stop, transport_stop, _drv_stop = rate_pane(
            start_row=0, after_screen=_CODEX_READY, menu_prefix=pre_notice)
        rid_stop = "2026-11-27_0910"
        _write_card(ts, "rl-stop-api")
        card_stop = ts.read_card("rl-stop-api")
        card_stop["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        card_stop["status"] = "in_progress"
        card_stop["crew_id"] = rid_stop
        ts._card_file("rl-stop-api").write_text(json.dumps(card_stop), encoding="utf-8")
        runs.prepare_run(rid_stop, card_slug="rl-stop-api", workspace="/w",
                         roles=card_stop["loadout"])
        runs.set_panes(rid_stop, {"AU": handle_stop.session_id})
        assert runlock.acquire(rid_stop, card_slug="rl-stop-api") is True
        monkeypatch.setattr(panes, "LiveTransport", lambda: transport_stop)
        try:
            tc = TestClient(appmod.app)
            resp = tc.post("/api/train/stop")
            assert resp.status_code == 200 and resp.json()["ok"] is True
        finally:
            runlock.force_release(rid_stop)
        assert pane_stop.picked == [2]
        assert any("STOP" in s for s in pane_stop.submitted)
        stop_log = runs.log_path(rid_stop).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 4% left · resets at 13:32 on 27 Nov"
                in stop_log)

        # 2) Coder switch retirement via ConveyorLoop._retire_coder1 on CO codex pane
        pane_sw, handle_sw, transport_sw, _drv_sw = rate_pane(
            start_row=0, after_screen=_CODEX_WEEKLY_READY)
        rid_sw = "2026-11-27_0911"
        _write_card(ts, "rl-coder-switch")
        _depart(env_loop, "rl-coder-switch", rid_sw)
        card_sw = ts.read_card("rl-coder-switch")
        card_sw["loadout"]["CO"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "high"}
        ts._card_file("rl-coder-switch").write_text(json.dumps(card_sw), encoding="utf-8")
        eng = _engine(env_loop, "rl-coder-switch", rid_sw, ScriptDriver(rid_sw, {}),
                      sleep=lambda *_a: None)
        eng.card = card_sw
        eng.transport = transport_sw
        eng.pane_handles["CO"] = panes.PaneHandle(
            role="CO", runtime="codex", session_id=handle_sw.session_id, cwd="/w")
        eng._retire_coder1(stop=True)
        assert pane_sw.picked == [2]
        assert any("CODER SWITCH" in s for s in pane_sw.submitted)
        sw_log = runs.log_path(rid_sw).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the CO pane; kept the current model "
                "(gpt-6.2-sol high) — weekly limit: only 1% left · resets at 13:32 on 27 Nov"
                in sw_log)

    def test_send_gate_preserves_initial_capture_only_notice_across_settle(
            self, env_loop, monkeypatch, rate_pane):
        """Audit rework #2: a weekly-limit notice present ONLY on the initial send-gate capture
        of the known rate-limit menu (gone on the settle reread and post-answer) is preserved."""
        import train_store as ts
        from conveyor_engine import runs
        from observatory import holo_terminal
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        pre_notice = "  ⚠ weekly limit: only 7% left · resets at 13:32 on 27 Nov\n\n"
        pane, handle, transport, _drv = rate_pane(
            start_row=0, after_screen=_CODEX_READY, menu_prefix=pre_notice)
        reads = {"n": 0}

        def _cap(_sid, lines=None, scrollback=None):
            reads["n"] += 1
            if reads["n"] >= 2:
                pane.menu_prefix = ""  # notice vanishes on settle reread and stays gone
            return pane.screen

        monkeypatch.setattr(holo_terminal, "capture", _cap)
        monkeypatch.setattr(holo_terminal, "capture_checked", lambda _sid, lines=None: pane.screen)

        rid = "2026-11-27_0912"
        _write_card(ts, "rl-init-notice")
        _depart(env_loop, "rl-init-notice", rid)
        card = ts.read_card("rl-init-notice")
        card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        ts._card_file("rl-init-notice").write_text(json.dumps(card), encoding="utf-8")

        class _Drv(ScriptDriver):
            def nudge(self, role, text):
                if role == "AU":
                    res = transport.send(handle, text, kind="turn")
                    self._respond("AU")
                    return res
                return super().nudge(role, text)

        eng = _engine(env_loop, "rl-init-notice", rid, _Drv(rid, {"AU": [("verdict", "PASS")]}),
                      sleep=lambda *_a: None)
        eng.card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        outcome, payload = eng._run_turn("AU")
        assert outcome == "verdict" and payload[0] == "PASS"
        assert pane.picked == [2]
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 7% left · resets at 13:32 on 27 Nov"
                in log_text)

    def test_midturn_preserves_monitor_notice_when_answerer_reread_drops_it(
            self, env_loop, rate_pane):
        """Audit rework #2: if the weekly-limit notice is visible during mid-turn monitor polling
        but disappears when LiveDriver.answer_popup rereads the same menu, the verified monitor
        notice is still preserved in the run log."""
        import train_store as ts
        from conveyor_engine import runs
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        pre_notice = "  ⚠ weekly limit: only 2% left · resets at 13:32 on 27 Nov\n\n"
        pane, _handle, _transport, live_drv = rate_pane(
            start_row=0, after_screen=_CODEX_READY, menu_prefix=pre_notice)

        rid = "2026-11-27_0913"
        _write_card(ts, "rl-mon-notice")
        _depart(env_loop, "rl-mon-notice", rid)
        card = ts.read_card("rl-mon-notice")
        card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        ts._card_file("rl-mon-notice").write_text(json.dumps(card), encoding="utf-8")
        st = {"polls": 0, "t": 1000.0, "nudges": 0}

        class _Drv(ScriptDriver):
            def nudge(self, r, text):
                st["nudges"] += 1
                if st["nudges"] == 1:
                    runs.append_log(rid, "Auditor", "auditor", "still checking")
                    return {"ok": True, "sent": True}
                return super().nudge(r, text)

            def screen(self, r):
                return pane.screen if r == "AU" else ""

            def answer_popup(self, r, view):
                pane.menu_prefix = ""  # notice gone when the pinned answerer rereads the same menu
                return live_drv.answer_popup(r, view)

        class _Sensor:
            def is_done_with_turn(self, _pane, _now, *, settle_s=None):
                st["polls"] += 1
                st["t"] += 3.0
                _poll_capped(st["polls"])
                if st["polls"] == 1:
                    return (True, "IDLE")
                return (False, "ASKING") if pane.showing else (True, "IDLE")

        drv = _Drv(rid, {"AU": [("verdict", "PASS")]})
        eng = _engine(env_loop, "rl-mon-notice", rid, drv, sleep=lambda *_a: None,
                      clock=lambda: st["t"])
        eng.card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        eng.sensor = _Sensor()
        outcome, detail = eng._run_turn("AU")
        assert outcome == "verdict" and detail[0] == "PASS"
        assert pane.picked == [2]
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 2% left · resets at 13:32 on 27 Nov"
                in log_text)

    def test_operator_stop_still_halts_panes_on_unreadable_card_or_corrupt_run_record(
            self, env_loop, monkeypatch):
        """Audit rework #2: optional loadout metadata reads (read_card raising UnicodeDecodeError,
        or read_run returning a non-dict on a legacy lock without card_slug) must NEVER prevent
        writing the stop marker or halting recorded panes."""
        import app as appmod
        import train_store as ts
        from conveyor_engine import panes, runlock, runs
        from starlette.testclient import TestClient
        from test_conveyor_loop import _write_card

        # Case 1: transient UnicodeDecodeError on first read_card call -> ESC + halt STILL land
        rid1 = "2026-11-27_0914"
        _write_card(ts, "rl-stop-badcard")
        c1 = ts.read_card("rl-stop-badcard")
        c1["status"] = "in_progress"
        c1["crew_id"] = rid1
        ts._card_file("rl-stop-badcard").write_text(json.dumps(c1), encoding="utf-8")
        runs.prepare_run(rid1, card_slug="rl-stop-badcard", workspace="/w")
        runs.set_panes(rid1, {"AU": "sid-au-badcard"})
        assert runlock.acquire(rid1, card_slug="rl-stop-badcard") is True
        rec1 = panes.DryRunTransport()
        monkeypatch.setattr(panes, "LiveTransport", lambda: rec1)
        orig_read_card = ts.read_card
        calls = {"n": 0}

        def _flaky_read_card(slug):
            calls["n"] += 1
            if calls["n"] == 1:
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte")
            return orig_read_card(slug)

        monkeypatch.setattr(ts, "read_card", _flaky_read_card)
        try:
            tc = TestClient(appmod.app)
            r1 = tc.post("/api/train/stop")
            assert r1.status_code == 200 and r1.json()["ok"] is True
        finally:
            runlock.force_release(rid1)
        assert runs.stop_requested(rid1) is True
        assert any(x["kind"] == "send_key" and x["key"] == "escape" for x in rec1.records)
        assert any(x["kind"] == "send" and x["send_kind"] == "stop" for x in rec1.records)
        assert ts.read_card("rl-stop-badcard")["status"] == "blocked"

        # Case 2: legacy lock with no card_slug + single non-dict read_run result on the new
        # metadata lookup -> HTTP 200 (never 500), stop marker written, and ESC + halt STILL land
        monkeypatch.setattr(ts, "read_card", orig_read_card)
        rid2 = "2026-11-27_0915"
        runs.prepare_run(rid2, card_slug="rl-stop-legacy", workspace="/w")
        runs.set_panes(rid2, {"CO": "sid-co-legacy"})
        assert runlock.acquire(rid2, card_slug="") is True
        rec2 = panes.DryRunTransport()
        monkeypatch.setattr(panes, "LiveTransport", lambda: rec2)
        orig_read_run = runs.read_run
        rr_calls = {"n": 0}

        def _flaky_read_run(rid):
            rr_calls["n"] += 1
            if rr_calls["n"] == 1:
                return "not-a-dict"
            return orig_read_run(rid)

        monkeypatch.setattr(runs, "read_run", _flaky_read_run)
        try:
            tc = TestClient(appmod.app)
            r2 = tc.post("/api/train/stop")
            assert r2.status_code == 200 and r2.json()["ok"] is True
        finally:
            monkeypatch.setattr(runs, "read_run", orig_read_run)
            runlock.force_release(rid2)
        assert runs.stop_requested(rid2) is True
        assert any(x["kind"] == "send_key" and x["key"] == "escape" for x in rec2.records)
        assert any(x["kind"] == "send" and x["send_kind"] == "stop" for x in rec2.records)

    def test_midturn_preserves_notice_when_removed_immediately_above_title_between_monitor_polls(
            self, env_loop, rate_pane):
        """Audit rework #3: if a weekly-limit notice sits immediately above 'Approaching rate
        limits' on monitor poll 1 (inside pv.excerpt) and is removed before monitor poll 2 while
        the same known menu stays up, the retained notice must survive the excerpt change and
        still be quoted in the run log (while a fresh post-answer notice still takes precedence)."""
        import train_store as ts
        from conveyor_engine import runs
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        notice_line = "  ⚠ weekly limit: only 2% left · resets at 13:32 on 27 Nov\n"

        def _run_case(rid: str, slug: str, *, after_screen: str, drop_menu_once: bool = False):
            pane, _handle, _transport, live_drv = rate_pane(
                start_row=0, after_screen=after_screen)
            _write_card(ts, slug)
            _depart(env_loop, slug, rid)
            card = ts.read_card(slug)
            card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
            ts._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
            st = {"polls": 0, "t": 1000.0, "nudges": 0, "screen_reads": 0}

            class _Drv(ScriptDriver):
                def nudge(self, r, text):
                    st["nudges"] += 1
                    if st["nudges"] == 1:
                        runs.append_log(rid, "Auditor", "auditor", "still checking")
                        return {"ok": True, "sent": True}
                    return super().nudge(r, text)

                def screen(self, r):
                    if r != "AU":
                        return ""
                    st["screen_reads"] += 1
                    if drop_menu_once and st["screen_reads"] == 2:
                        return after_screen  # menu vanished between poll 1 and later re-appearance
                    base = pane.screen
                    if pane.showing and st["screen_reads"] == 1:
                        return base.replace(
                            "  Approaching rate limits\n",
                            notice_line + "  Approaching rate limits\n",
                            1,
                        )
                    return base

                def answer_popup(self, r, view):
                    return live_drv.answer_popup(r, view)

            class _Sensor:
                def is_done_with_turn(self, _pane, _now, *, settle_s=None):
                    st["polls"] += 1
                    st["t"] += 3.0
                    _poll_capped(st["polls"])
                    if st["polls"] == 1:
                        return (True, "IDLE")
                    return (False, "ASKING") if pane.showing else (True, "IDLE")

            drv = _Drv(rid, {"AU": [("verdict", "PASS")]})
            eng = _engine(env_loop, slug, rid, drv, sleep=lambda *_a: None, clock=lambda: st["t"])
            eng.card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
            eng.sensor = _Sensor()
            outcome, detail = eng._run_turn("AU")
            assert outcome == "verdict" and detail[0] == "PASS"
            assert pane.picked == [2]
            return runs.log_path(rid).read_text(encoding="utf-8")

        # 1) Notice immediately above title on monitor poll 1, gone on poll 2+ and post-answer -> kept
        log1 = _run_case("2026-11-27_0916", "rl-mon2mon", after_screen=_CODEX_READY)
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 2% left · resets at 13:32 on 27 Nov"
                in log1)

        # 2) Fresh post-answer notice (1% left) still wins over the earlier monitor notice (2% left)
        log2 = _run_case("2026-11-27_0917", "rl-mon2mon-fresh", after_screen=_CODEX_WEEKLY_READY)
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 1% left · resets at 13:32 on 27 Nov"
                in log2)
        assert "only 2% left" not in log2

        # 3) If the menu disappears in between, the old notice is cleared and not leaked later
        log3 = _run_case("2026-11-27_0918", "rl-mon2mon-clear", after_screen=_CODEX_READY,
                         drop_menu_once=True)
        assert ("codex warned of approaching rate limits on the AU pane; "
                "kept the current model (gpt-6.2-sol xhigh)\n") in log3
        assert "only 2% left" not in log3

    def test_midturn_retains_notice_across_failed_answer_attempt_then_safe_retry(
            self, env_loop, monkeypatch, rate_pane):
        """Audit rework #4: if the first live answerer attempt gets a transient blank capture
        (sends zero keys, monitor confirms the same menu is still open), the earlier observed
        weekly-limit notice is retained and logged once the retry safely selects row 2."""
        import train_store as ts
        from conveyor_engine import runs
        from observatory import holo_terminal
        from test_conveyor_hold_resume import _engine
        from test_conveyor_loop import ScriptDriver, _depart, _write_card

        notice_line = "  ⚠ weekly limit: only 2% left · resets at 13:32 on 27 Nov\n"
        pane, _handle, _transport, live_drv = rate_pane(
            start_row=0, after_screen=_CODEX_READY)
        rid = "2026-11-27_0919"
        _write_card(ts, "rl-retry-notice")
        _depart(env_loop, "rl-retry-notice", rid)
        card = ts.read_card("rl-retry-notice")
        card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        ts._card_file("rl-retry-notice").write_text(json.dumps(card), encoding="utf-8")
        st = {"polls": 0, "t": 1000.0, "nudges": 0, "screen_reads": 0, "ans_calls": 0}

        orig_cap = holo_terminal.capture
        blank_once = {"armed": False}

        def _cap(sid, lines=None, scrollback=None):
            if blank_once["armed"]:
                blank_once["armed"] = False
                return ""  # transient blank capture on first answerer reread
            return orig_cap(sid, lines=lines, scrollback=scrollback)

        monkeypatch.setattr(holo_terminal, "capture", _cap)

        class _Drv(ScriptDriver):
            def nudge(self, r, text):
                st["nudges"] += 1
                if st["nudges"] == 1:
                    runs.append_log(rid, "Auditor", "auditor", "still checking")
                    return {"ok": True, "sent": True}
                return super().nudge(r, text)

            def screen(self, r):
                if r != "AU":
                    return ""
                st["screen_reads"] += 1
                base = pane.screen
                if pane.showing and st["screen_reads"] == 1:
                    return base.replace(
                        "  Approaching rate limits\n",
                        notice_line + "  Approaching rate limits\n",
                        1,
                    )
                return base

            def answer_popup(self, r, view):
                st["ans_calls"] += 1
                if st["ans_calls"] == 1:
                    blank_once["armed"] = True
                return live_drv.answer_popup(r, view)

        class _Sensor:
            def is_done_with_turn(self, _pane, _now, *, settle_s=None):
                st["polls"] += 1
                st["t"] += 3.0
                _poll_capped(st["polls"])
                if st["polls"] == 1:
                    return (True, "IDLE")
                return (False, "ASKING") if pane.showing else (True, "IDLE")

        drv = _Drv(rid, {"AU": [("verdict", "PASS")]})
        eng = _engine(env_loop, "rl-retry-notice", rid, drv, sleep=lambda *_a: None,
                      clock=lambda: st["t"])
        eng.card["loadout"]["AU"] = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"}
        eng.sensor = _Sensor()
        outcome, detail = eng._run_turn("AU")
        assert outcome == "verdict" and detail[0] == "PASS"
        assert st["ans_calls"] == 2
        assert pane.picked == [2]
        log_text = runs.log_path(rid).read_text(encoding="utf-8")
        assert "could not answer it" in log_text
        assert ("codex warned of approaching rate limits on the AU pane; kept the current model "
                "(gpt-6.2-sol xhigh) — weekly limit: only 2% left · resets at 13:32 on 27 Nov"
                in log_text)


class TestOwnArgumentCompletion:
    """agy 1.5.20 (live 2026-11-29): a typed ``/model <name>`` is answered with agy's own rows under
    the box, each a ``label  value`` pair. The menu belongs to the box only when exactly ONE row is
    lit and its label or value IS the typed argument; then the box reads as its draft."""

    @staticmethod
    def _screen(box, rows, foot=("", "  ↑/↓ Navigate · enter Select · tab Complete",
                                 " " * 120 + "auto · Gemini 4 Neon · low")):
        return "\n".join(["─" * 60, "> " + box, "─" * 60, *rows, *foot])

    @pytest.mark.parametrize("box,rows", [
        ("/model Gemini 3.8 Flash (Low)", ["> Gemini 3.8 Flash (Low)      gemini-3.8-flash-low"]),
        ("/model gemini-3.8-flash-low", ["> Gemini 3.8 Flash (Low)      gemini-3.8-flash-low"]),
        ("/model Gemini 4 Neon (High)", ["> Gemini 4 Neon (High)        gemini-4-neon-high",
                                         "  Gemini 4 Neon (XHigh)       gemini-4-neon-xhigh",
                                         "   ↓ 3 more"]),
    ])
    def test_the_lit_row_that_is_the_typed_argument_is_the_boxs_own(self, box, rows):
        v = popups.detect(self._screen(box, rows), "antigravity")
        assert v.draft == box and popups.owns_draft(v, [box]), v.as_dict()
        assert not popups.owns_draft(v, []), "a person's /model is still refused"

    @pytest.mark.parametrize("box,rows", [
        ("/model Gemini 4 Neon", ["> Gemini 4 Neon (High)        gemini-4-neon-high"]),  # ≠ typed
        ("/model Gemini 4 Neon (Low)", ["> Gemini 4 Neon (High)        gemini-4-neon-high",
                                        "> Gemini 4 Neon (Low)         gemini-4-neon-low"]),  # 2 lit
        ("/model Gemini 4 Neon (Low)", ["> Gemini 4 Neon (Low)         gemini-4-neon-low",
                                        "  Delete all sessions? (y/n)"]),                 # foreign
        ("/model x y", ["  x y         x-y"]),                                             # none lit
    ])
    def test_any_other_shape_is_still_a_pop_up(self, box, rows):
        v = popups.detect(self._screen(box, rows), "antigravity")
        assert not popups.owns_draft(v, [box]), v.as_dict()

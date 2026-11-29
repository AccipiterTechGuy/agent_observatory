"""The departure PRE-FLIGHT — absorb a pending codex update BEFORE any role pane spawns.

The incident this guards (train run 2026-07-14_0004): codex 0.144.3 booted a freshly spawned
AUDITOR pane into its "✨ Update available" menu, the boot driver's Enter accepted it, codex ran
`npm install -g @openai/codex`, printed "restart Codex" and EXITED — the pane died mid-run and the
run was lost.

The DETECTOR is pinned to the REAL captured pane from that run — ``pane_logs/closed/c606afaf9776.log``,
copied here byte-for-byte as ``fixtures/preflight/codex_update_menu_c606afaf9776.log``. That capture
is an ANSI-STRIPPED history (its layout escapes are gone, so the words collapsed together:
``2.Skip3.Skipuntilnextversion``), while a LIVE read comes back pyte-rendered with the rows laid out
on their own lines. The detector must match BOTH, which is why it flattens whitespace — and why the
tests below feed it both shapes of the same screen.

The ONE rule these tests exist to defend: **a keystroke is only ever sent to a screen we positively
recognized.** ``test_unknown_screen_*`` and ``test_menu_cursor_not_on_update_now_*`` assert NO key is
ever sent — a blind Enter into an unknown screen is exactly what killed run 0004.
"""
from __future__ import annotations

import os

import pytest

from conveyor_engine import panes, preflight

_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "preflight")
_CALIB_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "calibration")


def _fixture(name: str, *, base: str = _FIXTURES) -> str:
    with open(os.path.join(base, name), encoding="utf-8", errors="replace") as fh:
        return fh.read()


#: THE GOLDEN FIXTURE — the real run-0004 pane, verbatim (the ANSI-stripped capture form).
GOLDEN_MENU_LOG = _fixture("codex_update_menu_c606afaf9776.log")
#: The SAME screen as a live read renders it (pyte, rows laid out) — probed live off codex 0.144.4.
MENU_SCREEN = _fixture("codex_update_menu_screen.txt")
SUCCESS_SCREEN = _fixture("codex_update_success_screen.txt")
#: A booted codex at its input prompt — captured live from a real scratch pane (0.144.4).
CLEAN_SCREEN = _fixture("codex_clean_prompt_screen.txt")
#: An ARBITRARY menu that is NOT the update menu — codex's own trust prompt (calibration's fixture).
TRUST_SCREEN = _fixture("codex_trust_prompt.txt", base=_CALIB_FIXTURES)
#: Another arbitrary codex menu — its /model picker.
MODEL_PICKER_SCREEN = _fixture("codex_model.txt", base=_CALIB_FIXTURES)


# ===================================================================== A1: the detector
class TestDetector:
    """A1 — recognize the captured 0.144.3 menu; match neither a normal prompt nor another menu."""

    @pytest.mark.parametrize("screen, form", [
        (GOLDEN_MENU_LOG, "the REAL captured pane (ANSI-stripped capture form)"),
        (MENU_SCREEN, "the same screen as a live pyte render lays it out"),
    ])
    def test_golden_update_menu_is_recognized(self, screen, form):
        assert preflight.codex_update_menu(screen), f"the update menu must be recognized in {form}"

    @pytest.mark.parametrize("screen", [GOLDEN_MENU_LOG, MENU_SCREEN])
    def test_golden_menu_cursor_is_on_update_now(self, screen):
        """The accept path presses Enter ONLY because the cursor already sits on 'Update now'."""
        assert preflight.codex_cursor_on_update_now(screen)

    @pytest.mark.parametrize("screen, what", [
        (CLEAN_SCREEN, "a normal codex prompt"),
        (TRUST_SCREEN, "codex's trust menu (an arbitrary menu)"),
        (MODEL_PICKER_SCREEN, "codex's /model picker (an arbitrary menu)"),
        ("", "an empty screen"),
        ("Update available soon, maybe", "prose that merely mentions an update"),
        ("✨ Update available!  0.1 -> 0.2\nPress enter to continue", "the banner with NO rows"),
    ])
    def test_non_menu_screens_are_not_matched(self, screen, what):
        assert not preflight.codex_update_menu(screen), f"must NOT match {what}"

    def test_clean_prompt_is_recognized(self):
        assert preflight.codex_clean_prompt(CLEAN_SCREEN)

    @pytest.mark.parametrize("screen, what", [
        (GOLDEN_MENU_LOG, "the update menu"),
        (MENU_SCREEN, "the update menu (rendered)"),
        (TRUST_SCREEN, "the trust menu"),
        (MODEL_PICKER_SCREEN, "an OPEN /model picker (it keeps the persistent banner!)"),
        ("", "an empty screen"),
        ("some half-painted boot output", "junk"),
    ])
    def test_clean_prompt_is_not_a_menu_or_junk(self, screen, what):
        """'Clean' can NEVER be true of a screen we would otherwise have to answer.

        The picker case is the one that bit us: codex's banner card is PERSISTENT, so the three
        banner markers survive under every overlay — 'clean' has to mean 'nothing is asking me
        anything', not merely 'the banner is up'."""
        assert not preflight.codex_clean_prompt(screen), f"{what} is not a clean prompt"

    @pytest.mark.parametrize("screen, what", [
        (MENU_SCREEN, "the update menu"),
        (TRUST_SCREEN, "the trust menu"),
        (MODEL_PICKER_SCREEN, "the /model picker"),
    ])
    def test_awaiting_choice_sees_every_chooser(self, screen, what):
        assert preflight.awaiting_choice(screen), f"{what} is awaiting a choice"

    def test_a_clean_prompt_is_not_awaiting_a_choice(self):
        assert not preflight.awaiting_choice(CLEAN_SCREEN)

    def test_update_success_is_recognized(self):
        assert preflight.codex_update_succeeded(SUCCESS_SCREEN)
        # …and the REAL log ends with that same confirmation (it captured the whole update).
        assert preflight.codex_update_succeeded(GOLDEN_MENU_LOG)

    @pytest.mark.parametrize("screen", [MENU_SCREEN, CLEAN_SCREEN, ""])
    def test_update_success_not_claimed_early(self, screen):
        assert not preflight.codex_update_succeeded(screen)


# ================================================================== the simulated pane
class FakeTransport:
    """A scripted pane: each ``read_tail`` returns the next screen, recording every action.

    Mirrors the real transport's surface (spawn/read_tail/send_key/close), so the code under test
    is the SAME code that drives a live ptyd pane — only the screens are scripted.
    """

    def __init__(self, *scripts, spawn_ok: bool = True):
        #: one screen list per spawn (spawn #0 = the boot pane, spawn #1 = the restart proof)
        self.scripts = [list(s) for s in scripts]
        self.spawn_ok = spawn_ok
        self.actions: list = []
        self.spawns: list = []
        self._live: list = []

    def spawn(self, *, role, runtime, cwd, extra_args=None):
        self.spawns.append({"role": role, "runtime": runtime, "cwd": cwd,
                            "extra_args": list(extra_args or [])})
        self.actions.append(("spawn", runtime))
        if not self.spawn_ok:
            return None
        idx = len(self.spawns) - 1
        script = self.scripts[idx] if idx < len(self.scripts) else []
        handle = panes.PaneHandle(role=role, runtime=runtime, session_id=f"fake:{idx}", cwd=cwd)
        self._live.append(list(script))
        return handle

    def _script_for(self, handle):
        return self._live[int(handle.session_id.split(":")[1])]

    def read_tail(self, handle, lines: int = 40) -> str:
        script = self._script_for(handle)
        if not script:
            return ""
        return script[0] if len(script) == 1 else script.pop(0)   # last screen sticks

    def send_key(self, handle, key: str) -> dict:
        self.actions.append(("send_key", key))
        return {"ok": True}

    def send(self, handle, text, *, kind="brief", effort=None) -> dict:
        self.actions.append(("send", text))
        return {"ok": True}

    def wait_ready(self, handle, **kw) -> bool:
        return True

    def close(self, handle) -> dict:
        self.actions.append(("close", handle.session_id))
        return {"ok": True}

    @property
    def keys_sent(self) -> list:
        return [a[1] for a in self.actions if a[0] == "send_key"]


@pytest.fixture(autouse=True)
def _fast_preflight(monkeypatch):
    """Shrink the (generous, real) timeouts so the timeout PATHS are tested in milliseconds."""
    monkeypatch.setattr(preflight, "_POLL_S", 0.0)
    monkeypatch.setattr(preflight, "_BOOT_MAX_S", 0.3)
    monkeypatch.setattr(preflight, "_UPDATE_MAX_S", 0.3)
    monkeypatch.setattr(preflight, "_RESPAWN_MAX_S", 0.3)


@pytest.fixture(autouse=True)
def _ptyd_up(monkeypatch):
    """A healthy ptyd for every test, so none of them depends on the box's real daemon.
    :class:`TestPtydCheck` overrides it per test."""
    monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": True, "live": 1, "max": 32})


# ================================================================ A2: the accept flow
class TestAcceptFlow:
    """A2 — menu → Enter → success → close → respawn → clean prompt = PASS; any miss = FAIL."""

    def test_menu_accepted_update_absorbed_respawn_clean(self):
        """The full happy accept path: the update is absorbed BEFORE the run departs."""
        t = FakeTransport(
            [MENU_SCREEN, MENU_SCREEN, SUCCESS_SCREEN],       # boot pane: menu, then the update runs
            [CLEAN_SCREEN, CLEAN_SCREEN],                     # the re-spawn = the restart proof
        )
        r = preflight._codex_preflight(t)

        assert r.ok and r.state == "updated", r.detail
        assert t.keys_sent == ["enter"], "exactly ONE keystroke: the Enter that accepts 'Update now'"
        # both panes were spawned scratch + update-check-on, and BOTH were closed
        assert [s["runtime"] for s in t.spawns] == ["codex", "codex"]
        assert len(t.spawns) == 2, "the re-spawn IS the restart proof"
        assert t.actions.count(("close", "fake:0")) == 1 and t.actions.count(("close", "fake:1")) == 1
        assert "update ABSORBED" in r.line()

    def test_missing_success_text_fails(self):
        """Accepted the menu but codex never confirmed — we cannot prove the update ran. REFUSE."""
        t = FakeTransport([MENU_SCREEN, "Updating Codex via `npm install -g @openai/codex`..."])
        r = preflight._codex_preflight(t)

        assert not r.ok and r.state == "update_timeout", r.state
        assert "never confirmed" in r.detail
        assert ("close", "fake:0") in t.actions, "the scratch pane is closed even on a refusal"
        assert len(t.spawns) == 1, "a failed update must NOT respawn"

    def test_dirty_respawn_fails(self):
        """The update ran, but the fresh pane did NOT come up clean — refuse the departure."""
        t = FakeTransport(
            [MENU_SCREEN, SUCCESS_SCREEN],
            [MENU_SCREEN, MENU_SCREEN],      # still offering an update ⇒ the restart is NOT proven
        )
        r = preflight._codex_preflight(t)

        assert not r.ok and r.state == "respawn_dirty", r.state
        assert "did NOT come up at a clean prompt" in r.detail
        assert t.keys_sent == ["enter"], "we never Enter on the re-spawn's screen"

    def test_respawn_spawn_failure_fails(self):
        class OneShot(FakeTransport):
            def spawn(self, **kw):
                if len(self.spawns) >= 1:
                    self.spawns.append(kw)
                    return None                    # the second spawn (the restart proof) fails
                return super().spawn(**kw)

        t = OneShot([MENU_SCREEN, SUCCESS_SCREEN])
        r = preflight._codex_preflight(t)
        assert not r.ok and r.state == "respawn_failed", r.state


class TestCleanPath:
    """A3 (unit half) — the common case: no update pending, pre-flight passes in seconds."""

    def test_clean_prompt_passes_without_a_single_keystroke(self):
        t = FakeTransport([CLEAN_SCREEN, CLEAN_SCREEN])
        r = preflight._codex_preflight(t)

        assert r.ok and r.state == "clean", r.detail
        assert t.keys_sent == [], "a clean prompt needs NO keystroke at all"
        assert len(t.spawns) == 1, "no update ⇒ no re-spawn"
        assert ("close", "fake:0") in t.actions
        assert "clean prompt, no update pending" in r.line()

    def test_scratch_pane_is_a_tmp_cwd_with_the_pane_local_update_check(self, tmp_path, monkeypatch):
        """The pane-local `-c` override is the ONLY place the check is re-enabled — never the
        operator's ~/.codex/config.toml. And the cwd is a scratch dir, NEVER the card's repo."""
        monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", str(tmp_path))
        t = FakeTransport([CLEAN_SCREEN, CLEAN_SCREEN])
        preflight._codex_preflight(t)

        spawn = t.spawns[0]
        assert spawn["extra_args"] == ["-c", "check_for_update_on_startup=true"]
        assert spawn["cwd"] == str(tmp_path)

    def test_trust_menu_on_the_way_is_dismissed_then_the_prompt_is_reached(self, monkeypatch):
        """A scratch pane in a tmp cwd can boot into 'do you trust this directory?' first.

        LIVE (probed on this card): a codex pane spawned in an untrusted cwd shows the trust menu
        BEFORE it could ever show an update menu. It is positively recognized, so it is answered
        (the ONLY other screen we are allowed to touch) — and then the boot poll carries on.

        The menu persists across reads until it is answered, so the script repeats it: the dismisser
        does its own read, and would otherwise see the screen that comes AFTER the menu it is
        supposed to be looking at. The boot budget is widened past the dismisser's post-Enter settle.
        """
        monkeypatch.setattr(preflight, "_BOOT_MAX_S", 10.0)
        t = FakeTransport([TRUST_SCREEN, TRUST_SCREEN, CLEAN_SCREEN, CLEAN_SCREEN])
        r = preflight._codex_preflight(t)

        assert r.ok and r.state == "clean", r.detail
        assert t.keys_sent == ["enter"], "the trust menu is answered — on its affirmative row"


# ============================================ A4: unknown screens and timeouts REFUSE, loudly
class TestRefusals:
    """A4 — never blind-Enter an unrecognized screen; refuse and name what was on it."""

    def test_unknown_screen_refuses_and_sends_no_keystroke(self):
        """THE run-0004 RULE. An unknown menu is reported, never answered."""
        unknown = ("⚠ Something entirely new\n"
                   "› 1. Do the thing\n  2. Do the other thing\n\n  Press enter to continue")
        t = FakeTransport([unknown, unknown, unknown])
        r = preflight._codex_preflight(t)

        assert not r.ok and r.state == "unknown_screen", r.state
        assert t.keys_sent == [], "NOT ONE keystroke may reach a screen we did not recognize"
        line = r.line()
        assert "REFUSING to depart" in line
        assert "Something entirely new" in line, "the skip line must name what the screen showed"
        assert ("close", "fake:0") in t.actions, "the scratch pane is still cleaned up"

    def test_silent_pane_times_out_and_refuses(self):
        t = FakeTransport([""])
        r = preflight._codex_preflight(t)

        assert not r.ok and r.state == "timeout", r.state
        assert t.keys_sent == []
        assert "the pane showed NOTHING" in r.line()

    def test_menu_with_cursor_elsewhere_refuses_rather_than_guessing(self):
        """The menu is real, but the cursor is on 'Skip' — Enter would select the WRONG row."""
        wrong_cursor = MENU_SCREEN.replace("› 1. Update now", "  1. Update now") \
                                  .replace("  2. Skip", "› 2. Skip")
        t = FakeTransport([wrong_cursor, wrong_cursor, wrong_cursor])
        r = preflight._codex_preflight(t)

        assert not r.ok and r.state == "menu_cursor_unexpected", r.state
        assert t.keys_sent == [], "we do not press Enter on a row we did not expect"
        assert "cursor is NOT on '1. Update now'" in r.detail

    def test_an_open_model_picker_is_not_clean_it_refuses(self):
        """REGRESSION (audit, defect 1). Codex's banner card is PERSISTENT — every overlay renders
        BELOW it — so the /model picker screen still carries all three banner markers. The clean
        detector matched it, the pre-flight PASSed on an open menu, and a screen we should have
        refused would have been departed on. Driven by the REAL /model picker fixture."""
        assert not preflight.codex_clean_prompt(MODEL_PICKER_SCREEN), \
            "an OPEN picker is not a clean prompt — it is a screen awaiting a choice"

        t = FakeTransport([MODEL_PICKER_SCREEN, MODEL_PICKER_SCREEN, MODEL_PICKER_SCREEN])
        r = preflight._codex_preflight(t)
        assert not r.ok and r.state == "unknown_screen", r.state
        assert t.keys_sent == [], "an unrecognized menu gets NO keystroke"

    def test_a_close_that_does_not_take_fails_closed(self):
        """REGRESSION (audit, defect 2). A close returning not-ok used to be swallowed: the
        pre-flight PASSed and the departure proceeded while the scratch codex pane it spawned was
        still LIVE. A pre-flight that cannot prove it cleaned up has not passed."""
        t = FakeTransport([CLEAN_SCREEN, CLEAN_SCREEN])
        t.close = lambda h: {"ok": False, "error": "ptyd unreachable"}

        r = preflight._codex_preflight(t)
        assert not r.ok and r.state == "close_failed", r.state
        assert "could NOT be closed" in r.detail and "ptyd unreachable" in r.detail

    def test_a_close_that_does_not_take_after_the_update_also_fails_closed(self):
        """The same on the ACCEPT path — and there a surviving pane would also mean the 're-spawn'
        was never a restart."""
        t = FakeTransport([MENU_SCREEN, SUCCESS_SCREEN], [CLEAN_SCREEN, CLEAN_SCREEN])
        t.close = lambda h: {"ok": False, "error": "DELETE did not take"}

        r = preflight._codex_preflight(t)
        assert not r.ok and r.state == "close_failed", r.state
        assert len(t.spawns) == 1, "a pane we could not close must NOT be followed by a re-spawn"

    def test_a_pane_that_is_already_gone_counts_as_closed(self):
        """The other side of failing closed — do not invent a failure. Codex EXITS ITSELF after an
        update ('Please restart Codex'), so the pane may be gone before we DELETE it; ptyd's 404
        means 'not running', which is exactly the outcome the close is for."""
        t = FakeTransport([CLEAN_SCREEN, CLEAN_SCREEN])
        t.close = lambda h: {"ok": False, "error": "no such session"}

        r = preflight._codex_preflight(t)
        assert r.ok and r.state == "clean", r.state

    def test_spawn_failure_refuses(self):
        t = FakeTransport([CLEAN_SCREEN], spawn_ok=False)
        r = preflight._codex_preflight(t)

        assert not r.ok and r.state == "spawn_failed"
        assert "could not spawn a scratch codex pane" in r.line()

    def test_a_crashing_preflight_refuses_it_never_fails_open(self, monkeypatch):
        def boom(_transport):
            raise RuntimeError("ptyd exploded")
        monkeypatch.setitem(preflight._PREFLIGHTS, "codex", boom)

        r = preflight.check_departure(_card("codex"), transport=FakeTransport())
        assert not r.ok and r.state == "crashed"
        assert "ptyd exploded" in r.detail


# =========================================================== the per-runtime seam + dispatch
def _card(*agents: str) -> dict:
    roles = ("SU", "CO", "AU", "CO2")          # a 4th agent = the optional second coder
    return {"slug": "a-card",
            "loadout": {r: {"agent": a} for r, a in zip(roles, agents)}}


class TestSeam:
    # CHANGED 2026-11-12 (card "pop-up guard", W3): claude joined the seam — its boot can show a new
    # pop-up with any release (run 2026-11-12_0001), so a claude card now gets ONE scratch claude
    # pane before departing. These three tests pinned the old table ("codex is the only one"); the
    # property they defend is unchanged: one entry per runtime, one check per runtime per departure,
    # and a card with NO pre-flight runtime spawns nothing (now shown with an opencode card).
    def test_the_seam_holds_codex_and_claude(self):
        """The seam: another CLI's pre-flight is a new entry HERE and nothing else."""
        assert list(preflight._PREFLIGHTS) == ["codex", "claude"]

    @pytest.mark.parametrize("agents, expected", [
        (("claude", "claude", "claude"), ["claude"]),      # deduped — ONE check per departure
        (("claude", "claude", "codex"), ["claude", "codex"]),
        (("codex", "codex", "codex"), ["codex"]),
        (("codex", "claude", "opencode"), ["codex", "claude"]),
        # the optional second coder is a seat that may spawn mid-run: its runtime is checked too
        (("claude", "claude", "claude", "codex"), ["claude", "codex"]),
        (("claude", "claude", "claude", "claude"), ["claude"]),
        (("opencode", "opencode", "opencode"), []),
    ])
    def test_runtimes_needing_preflight(self, agents, expected):
        assert preflight.runtimes_needing_preflight(_card(*agents)) == expected

    def test_a_card_without_a_preflight_runtime_spawns_no_pane_at_all(self):
        t = FakeTransport()
        r = preflight.check_departure(_card("opencode", "opencode", "opencode"), transport=t)

        assert r.ok and r.state == "not_applicable"
        assert t.spawns == [], "a card with no pre-flight runtime must not spawn a pre-flight pane"

    def test_check_departure_runs_the_codex_preflight_once(self):
        t = FakeTransport([CLEAN_SCREEN, CLEAN_SCREEN])
        r = preflight.check_departure(_card("codex", "codex", "codex"), transport=t)

        assert r.ok and r.state == "clean"
        assert len(t.spawns) == 1, "exactly ONE pre-flight per departure, not one per role"

    def test_every_outcome_is_audited(self):
        lines: list = []
        preflight.check_departure(_card("codex"), transport=FakeTransport([CLEAN_SCREEN] * 2),
                                  audit=lines.append)
        assert any("pre-flight codex" in l for l in lines), lines


# ================================================ the DEPARTURE HOOK (the thing that saves a run)
class TestDeparturePath:
    """The pre-flight is called ONCE per departure, BEFORE any role pane spawns.

    A refusal must stop the departure while the card is still 🚉 ON RAILS: no board write, no
    workspace, no run dir — and above all NO ROLE PANE (a role pane meeting the update menu is
    precisely what run 0004 was).
    """

    @pytest.fixture
    def spy(self, monkeypatch, tmp_path):
        """Trip-wires on everything a departure does AFTER the pre-flight."""
        from conveyor_engine import departure, transitions, workspace

        # A refusal RECORDS into the one-slot departure-error window — which lives in the PACKAGE
        # dir. Without this redirect the suite would write the REAL slot and pop a bogus "REFUSING
        # to depart" error onto the operator's live /train page. Every test here gets a tmp slot.
        monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE", str(tmp_path / "slot.json"))
        calls: list = []
        monkeypatch.setattr(workspace, "prepare",
                            lambda *a, **k: calls.append("workspace.prepare") or
                            workspace.WorkspacePlan(path="", branch="", base_ref="", repo_root="",
                                                    is_worktree=False, note="stopped by the spy"))
        monkeypatch.setattr(transitions, "depart",
                            lambda *a, **k: calls.append("BOARD WRITE (transitions.depart)"))
        monkeypatch.setattr(panes, "depart_panes",
                            lambda *a, **k: calls.append("ROLE PANE SPAWNED") or [])
        return calls

    def test_a_failed_preflight_refuses_the_departure_and_touches_nothing(self, spy, monkeypatch):
        """Stubs only the codex PROBE, so the real ``check_departure`` + audit + departure hook all
        run — the wiring under test is the wiring that ships."""
        from conveyor_engine import departure

        refusal = preflight.PreflightResult(
            runtime="codex", state="unknown_screen",
            detail="codex showed a screen the pre-flight does not recognize",
            screen="⚠ some menu nobody has ever seen")
        monkeypatch.setitem(preflight._PREFLIGHTS, "codex", lambda _t: refusal)

        lines: list = []
        status, run_id = departure.depart_and_run(_card("codex"), audit=lines.append)

        assert run_id is None, "no run may be minted for a refused departure"
        assert status.startswith("refused: "), status
        assert spy == [], f"a refused departure must do NOTHING else — it did: {spy}"
        # the skip line is LOUD and names the observed screen
        assert "REFUSING to depart" in status
        assert "some menu nobody has ever seen" in status
        assert any("REFUSING to depart" in l for l in lines), "the refusal reaches the engine log"

    def test_the_refusal_is_surfaced_on_train(self, spy, monkeypatch):
        """A refused departure creates no run, so it has no run log — it goes to the one-slot
        departure-error window the /train page renders. (``spy`` redirects the slot to tmp.)"""
        from conveyor_engine import departure, panel_error_antigravity as panel_error

        monkeypatch.setitem(
            preflight._PREFLIGHTS, "codex",
            lambda _t: preflight.PreflightResult(runtime="codex", state="unknown_screen",
                                                 detail="an unrecognized boot screen",
                                                 screen="⚠ nobody knows what this is"))
        departure.depart_and_run(_card("codex"))

        slot = panel_error.read()
        assert slot and slot["kind"] == "preflight_failed", slot
        assert slot["runtime"] == "codex"
        assert "nobody knows what this is" in slot["detail"], "the operator sees the actual screen"

    def test_a_passing_preflight_lets_the_departure_proceed(self, spy, monkeypatch):
        """PASS ⇒ the departure carries on exactly as before (here: straight into workspace.prepare,
        which the spy stubs out — proving the pre-flight is the gate BEFORE it, and only that)."""
        from conveyor_engine import departure

        monkeypatch.setitem(preflight._PREFLIGHTS, "codex",
                            lambda _t: preflight.PreflightResult(runtime="codex", state="clean"))
        status, run_id = departure.depart_and_run(_card("codex"))

        assert spy == ["workspace.prepare"], "the departure proceeded past the pre-flight"
        assert status == "refused: stopped by the spy" and run_id is None   # the spy's own halt

    def test_the_preflight_runs_before_the_workspace_is_even_prepared(self, spy, monkeypatch):
        """Order matters: a refusal must land before ANY side effect, not after a worktree exists."""
        from conveyor_engine import departure

        order: list = []

        def _probe(_transport):
            order.append("preflight")
            return preflight.PreflightResult(runtime="codex", state="clean")
        monkeypatch.setitem(preflight._PREFLIGHTS, "codex", _probe)

        departure.depart_and_run(_card("codex"))
        assert order + spy == ["preflight", "workspace.prepare"]

    def test_ptyd_down_refuses_the_departure_and_the_card_stays_on_rails(self, spy, monkeypatch):
        """Run 2026-10-18_0001: a claude-only card departed with ptyd down and went ⛔ after 0s.
        Now the pre-flight refuses first — no worktree, no board write, no pane — and the refusal
        reaches the /train window naming ptyd."""
        from conveyor_engine import departure, panel_error_antigravity as panel_error

        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": False})
        status, run_id = departure.depart_and_run(_card("claude", "claude", "claude"))

        assert run_id is None and status.startswith("refused: "), status
        assert "ptyd" in status and "suitectl.py start ptyd" in status
        assert spy == [], f"a refused departure must do NOTHING else — it did: {spy}"
        slot = panel_error.read()
        assert slot and slot["kind"] == "preflight_failed" and slot["runtime"] == "ptyd", slot


# ======================================================= the ptyd check (every card, first)
_REAL_PTYD_HEALTH = preflight._ptyd_health      # captured before the autouse stub replaces it


class TestPtydCheck:
    """Every role pane is a ptyd session, so ptyd down or full refuses EVERY card — before any
    runtime pre-flight spawns a scratch pane, and without quoting a screen that never existed."""

    def test_ptyd_down_refuses_a_claude_only_card(self, monkeypatch):
        """The incident shape: a claude-only card has no runtime pre-flight, and used to depart."""
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": False})
        lines: list = []
        r = preflight.check_departure(_card("claude", "claude", "claude"),
                                      transport=FakeTransport(), audit=lines.append)

        assert not r.ok and r.state == "ptyd_down"
        assert "suitectl.py start ptyd" in r.line()
        assert "the pane showed" not in r.line(), "no pane was spawned — there is no screen"
        assert lines == [r.line()], "the refusal reaches the engine log"

    def test_ptyd_down_refuses_before_the_codex_preflight_spawns_anything(self, monkeypatch):
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": False})
        t = FakeTransport([CLEAN_SCREEN] * 2)
        r = preflight.check_departure(_card("codex"), transport=t)

        assert r.state == "ptyd_down"
        assert t.spawns == [], "no scratch codex pane against a daemon that is not there"

    def test_ptyd_at_its_session_cap_refuses(self, monkeypatch):
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": True, "live": 32, "max": 32})
        r = preflight.check_departure(_card("claude", "claude", "claude"), transport=FakeTransport())

        assert not r.ok and r.state == "ptyd_full"
        assert "32/32" in r.line()

    def test_a_crashing_probe_refuses_it_never_fails_open(self, monkeypatch):
        def boom():
            raise ValueError("ptyd sent garbage")
        monkeypatch.setattr(preflight, "_ptyd_health", boom)
        r = preflight.check_departure(_card("claude", "claude", "claude"), transport=FakeTransport())

        assert not r.ok and r.state == "ptyd_down"

    def test_ptyd_up_hands_over_to_the_runtime_checks(self, monkeypatch):
        monkeypatch.setattr(preflight, "_ptyd_health", lambda: {"ok": True, "live": 3, "max": 32})
        assert preflight.ptyd_check().ok
        assert preflight.ptyd_check().line() == "pre-flight ptyd: ✓ ptyd up (3/32 sessions)"
        t = FakeTransport([CLEAN_SCREEN, CLEAN_SCREEN])
        assert preflight.check_departure(_card("codex"), transport=t).state == "clean"
        assert len(t.spawns) == 1

    def test_a_refused_connection_is_ptyd_down(self, monkeypatch):
        """The REAL probe against a closed port — the exact ``Connection refused`` of run
        2026-10-18_0001 — must read as down, not crash and not pass."""
        import socket

        from observatory import config, ptyd_client

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]               # closed again when the block exits
        monkeypatch.setattr(preflight, "_ptyd_health", _REAL_PTYD_HEALTH)
        monkeypatch.setattr(config, "PTYD_BASE", f"http://127.0.0.1:{port}")
        ptyd_client.reset()
        try:
            r = preflight.ptyd_check()
        finally:
            ptyd_client.reset()                      # the next test rebuilds on the real base
        assert r.state == "ptyd_down", r.line()
        assert str(port) in r.line()


# ======================================== 2026-11-11: a stuck Codex service (common/codex_service)
SERVICE_CRASH_SCREEN = (
    ">_ OpenAI Codex (v0.167.0)   ~/scratch\n› Ask Codex to do anything    ? for shortcuts\n"
    "Error: account/read failed during TUI bootstrap: account/read failed: failed to load\n"
    "workspace requirements: other error (code -32603)\n")


class TestStuckCodexService:
    def test_crash_is_recognised_at_once_repaired_and_rechecked(self, monkeypatch):
        calls = []
        monkeypatch.setattr(preflight, "_restart_codex_service",
                            lambda: calls.append(1) or {"ok": True, "detail": "Codex service restarted"})
        monkeypatch.setattr(preflight, "_BOOT_MAX_S", 10.0)   # proves we do NOT wait the budget out
        t = FakeTransport([SERVICE_CRASH_SCREEN], [CLEAN_SCREEN, CLEAN_SCREEN])
        r = preflight._codex_preflight(t)
        assert r.ok and r.state == "clean", r.detail
        assert calls == [1] and len(t.spawns) == 2
        assert ("close", "fake:0") in t.actions and ("close", "fake:1") in t.actions
        assert "stuck Codex service repaired" in r.checks[0]
        assert t.keys_sent == [], "a crashed pane gets no keystroke"

    def test_failed_repair_refuses_with_the_cause_and_the_manual_fix(self, monkeypatch):
        monkeypatch.setattr(preflight, "_restart_codex_service",
                            lambda: {"ok": False, "detail": "exited 1"})
        t = FakeTransport([SERVICE_CRASH_SCREEN])
        r = preflight._codex_preflight(t)
        assert not r.ok and r.state == "service_stuck"
        assert "failed to load workspace requirements" in r.detail
        assert "codex app-server daemon restart" in r.detail and len(t.spawns) == 1

    def test_second_crash_after_repair_refuses_without_looping(self, monkeypatch):
        calls = []
        monkeypatch.setattr(preflight, "_restart_codex_service",
                            lambda: calls.append(1) or {"ok": True, "detail": "restarted"})
        t = FakeTransport([SERVICE_CRASH_SCREEN], [SERVICE_CRASH_SCREEN])
        r = preflight._codex_preflight(t)
        assert not r.ok and r.state == "service_stuck" and "still died" in r.detail
        assert calls == [1] and len(t.spawns) == 2

    def test_repair_switch_off_refuses(self, monkeypatch):
        monkeypatch.setenv("CODEX_SERVICE_SELF_HEAL", "0")
        t = FakeTransport([SERVICE_CRASH_SCREEN])
        r = preflight._codex_preflight(t)
        assert r.state == "service_stuck" and "switched off" in r.detail

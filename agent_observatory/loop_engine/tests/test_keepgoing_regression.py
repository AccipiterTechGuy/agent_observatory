"""END-TO-END regression for the keep-going path — the 2026-07-18 card.

These are INTEGRATION tests, not unit tests: each drives the real pipeline
``evidence text → watcher → runner.run_tick → supervisor → persisted schedule → sender``
with a fake ptyd/recorder, a real ruleset loaded from the real rule files, and a real state.json on
disk. What they pin down is behaviour that unit tests missed twice:

  * the keep-going that was LOST on pane 0ba06a0ce106 after a Claude session-limit banner, because
    detection ran off a malformed recorder transcript and the retry was keyed to the banner still
    being visible (test_claude_session_limit_*);
  * the 2026-07-17 false positives and the 3-sends-in-3-minutes burn (test_false_positive_*,
    test_schedule_beats_fingerprint).

Every test asserts the SEND COUNT, because that is the thing that actually costs tokens.
"""
from __future__ import annotations

import json

import pytest

from loop_engine import incidents, runner, state_store
from loop_engine.models import EngineConfig, PaneSnapshot
from loop_engine.patterns import load_ruleset


# ── harness ───────────────────────────────────────────────────────────────────────────────────────
class Fake:
    """A scriptable stand-in for the whole outside world (ptyd screen, recorder stat, sender)."""

    def __init__(self, pane: PaneSnapshot, screen: str = "", config: EngineConfig | None = None):
        self.pane = pane
        self.screen = screen
        self.config = config or EngineConfig(
            enabled=True, auto_enroll=True, continue_word="keep going",
            allowed_words=("continue", "keep going"), dry_run=False)
        self.sends: list[tuple[str, str]] = []
        self.t = 1_000_000.0
        self._seq = 0

    # -- the injected Deps seams --
    def gather_panes(self):
        return [self.pane]

    def read_tail(self, sid):
        return self.screen

    def stat(self, sid):
        # size changes whenever the screen does, which is the runner's cheap "something happened"
        # gate — exactly how the real recorder stat behaves.
        return {"size": len(self.screen) + self._seq, "mtime": self.t, "exists": True}

    def load_config(self):
        return self.config

    def send(self, pane_id, word, allowed, dry_run):
        if word not in set(allowed):
            return {"ok": False, "sent": False, "reason": "not_allowlisted"}
        if dry_run:
            return {"ok": True, "sent": False, "reason": "dry_run"}
        self.sends.append((pane_id, word))
        return {"ok": True, "sent": True, "reason": "sent"}

    def now(self):
        return self.t

    def deps(self, is_prompt=None):
        return runner.Deps(gather_panes=self.gather_panes, read_tail=self.read_tail,
                           stat=self.stat, load_config=self.load_config, send=self.send,
                           is_prompt=is_prompt or (lambda _t: False), now=self.now)

    # -- driving --
    def set_screen(self, screen: str):
        self.screen = screen
        self._seq += 1          # guarantee the change gate opens even on same-length text

    def set_state(self, visual_state: str):
        self.pane = PaneSnapshot(pane_id=self.pane.pane_id, visual_state=visual_state,
                                 cwd=self.pane.cwd, command=self.pane.command)

    def advance(self, seconds: float):
        self.t += seconds


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A real run_tick loop over a real ruleset, with engine state isolated to tmp_path."""
    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))
    ruleset = load_ruleset()

    def make(pane=None, screen="", config=None, is_prompt=None):
        pane = pane or PaneSnapshot(pane_id="0ba06a0ce106", visual_state="idle")
        fake = Fake(pane, screen, config)
        records: dict = {}
        ram: dict = {}

        def tick():
            return runner.run_tick(fake.deps(is_prompt), ruleset, records, ram)

        fake.tick = tick                      # type: ignore[attr-defined]
        fake.records = records                # type: ignore[attr-defined]
        return fake

    make.ruleset = ruleset                    # type: ignore[attr-defined]
    return make


def _incident_rows(tmp_path):
    path = tmp_path / "incidents.jsonl"
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


# The exact banner from the card.
CLAUDE_LIMIT = "You have hit your session limit, resets 10:50pm Europe/Athens"
CODEX_CAPACITY = "⚠ Selected model is at capacity. Please try a different model."


def _screen(*lines: str) -> str:
    """A realistic Claude Code screen: banner plus the usual chrome around it."""
    return "\n".join([
        "● Reading agent_observatory/loop_engine/supervisor.py",
        "",
        *lines,
        "",
        "─" * 60,
        "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 4 agents",
    ])


# ── the card's headline case ──────────────────────────────────────────────────────────────────────
def test_claude_session_limit_schedules_exactly_one_keep_going(engine, tmp_path):
    """REQ 3 — the exact banner ⇒ ONE keep going at reset + the 3-minute safety buffer."""
    e = engine(screen=_screen(CLAUDE_LIMIT))
    e.tick()
    rec = e.records["0ba06a0ce106"]
    assert rec.armed_rule == "claude_code_session_limit_with_clock_reset"
    assert rec.armed_send_at is not None and rec.armed_send_at > e.t
    assert e.sends == []                                   # nothing typed yet — it is a WAIT

    armed = [r for r in _incident_rows(tmp_path) if r.get("event") == "schedule_armed"]
    assert len(armed) == 1, "arming must leave visible audit evidence"
    assert armed[0]["safety_buffer_minutes"] == 3
    assert CLAUDE_LIMIT in armed[0]["matched_line"]

    # jump to the reset moment; the pane is idle and clean
    e.t = rec.armed_send_at
    e.set_screen(_screen("> "))
    e.tick()
    assert e.sends == [("0ba06a0ce106", "keep going")], "exactly one keep going at the reset"

    # and it does not send again on the following ticks (the word echoes, the screen changes)
    for echo in ("> keep going", "● Working…", "> "):
        e.advance(12)
        e.set_screen(_screen(echo))
        e.tick()
    assert len(e.sends) == 1, f"expected exactly 1 send, got {e.sends}"


def test_schedule_survives_banner_scrolling_away(engine):
    """REQ 2 — the promise is NOT erased because the evidence stopped matching."""
    e = engine(screen=_screen(CLAUDE_LIMIT))
    e.tick()
    fire_at = e.records["0ba06a0ce106"].armed_send_at

    # Walk through the waiting window in fifths. The window length is derived from the banner's real
    # wall-clock reset, so the steps MUST be relative to it — fixed-size steps made this test pass or
    # fail depending on the time of day it ran.
    step = (fire_at - e.t) / 5.0
    for state, screen in [("idle", _screen("● Reading files…")),
                          ("working", _screen("● Thinking…")),
                          ("idle", _screen("❯ totally different content")),
                          ("idle", _screen("> "))]:
        e.advance(step)
        e.set_state(state)
        e.set_screen(screen)
        e.tick()
    assert e.t < fire_at, "the walk must stay INSIDE the waiting window"
    rec = e.records["0ba06a0ce106"]
    assert rec.armed_send_at == fire_at, "the reset promise must survive the banner disappearing"
    assert e.sends == []

    e.t = fire_at
    e.tick()
    assert len(e.sends) == 1


def test_schedule_survives_a_restart(engine, tmp_path, monkeypatch):
    """REQ 2 — 'durably preserve': an armed retry must outlive the observatory process."""
    e = engine(screen=_screen(CLAUDE_LIMIT))
    e.tick()
    fire_at = e.records["0ba06a0ce106"].armed_send_at

    reloaded = state_store.load()             # what a fresh process would read from state.json
    assert reloaded["0ba06a0ce106"].armed_send_at == fire_at
    assert reloaded["0ba06a0ce106"].armed_rule == "claude_code_session_limit_with_clock_reset"

    e2 = engine(screen=_screen("> "))         # a "restarted" engine, records rebuilt from disk
    e2.records.update(reloaded)
    e2.t = fire_at
    e2.tick()
    assert len(e2.sends) == 1, "the promise must still fire after a restart"


def test_armed_send_defers_while_busy_and_at_a_prompt(engine, tmp_path):
    """REQ 2 — at send time, re-check live/nudgeable/not-busy/not-awaiting-human."""
    e = engine(screen=_screen(CLAUDE_LIMIT))
    e.tick()
    fire_at = e.records["0ba06a0ce106"].armed_send_at

    e.t = fire_at
    e.set_state("working")                    # busy at the moment the promise comes due
    e.tick()
    assert e.sends == []
    assert e.records["0ba06a0ce106"].has_armed_schedule, "busy must DEFER, never drop, the promise"

    e.set_state("waiting")                    # now waiting on a human
    e.advance(120)
    e.tick()
    assert e.sends == []
    assert e.records["0ba06a0ce106"].has_armed_schedule

    deferred = [r for r in _incident_rows(tmp_path) if r.get("event") == "schedule_deferred"]
    assert {r["reason"] for r in deferred} == {"busy", "asking"}

    e.set_state("idle")                       # free at last
    e.advance(120)
    e.tick()
    assert len(e.sends) == 1


def test_no_send_into_a_human_prompt(engine):
    """REQ 5 — never type into a pane awaiting a human answer, even with a due promise."""
    prompt_screen = _screen(CLAUDE_LIMIT, "Do you want to proceed? (y/n)")
    e = engine(screen=_screen(CLAUDE_LIMIT), is_prompt=lambda t: "(y/n)" in t)
    e.tick()
    e.t = e.records["0ba06a0ce106"].armed_send_at
    e.set_screen(prompt_screen)
    e.tick()
    assert e.sends == [], "a y/n prompt is an absolute no-send"
    assert e.records["0ba06a0ce106"].has_armed_schedule


# ── the malformed-transcript cases the card calls out ─────────────────────────────────────────────
# The exact malformed shape the recorder used to hand the engine: a whole alt-screen repaint whose
# cursor moves were stripped without newline substitutes, so every row ran together. The banner is in
# there, but "agentsYou" has no word boundary — a structural pattern cannot and SHOULD NOT match it.
COLLAPSED_REPAINT = ("● Reading files…❯ ← 4 agents" + CLAUDE_LIMIT
                     + "⏵⏵ bypass permissions on (shift+tab to cycle) · ← 4 agentsChecking for updates")


def test_malformed_recorder_transcript_alone_does_not_detect(engine):
    """REQ 1 — WHY the trigger source had to move.

    Pinning the failure itself: off the collapsed transcript the banner is undetectable, which is
    exactly how the keep-going was lost on pane 0ba06a0ce106. The fix is not a cleverer pattern (a
    pattern loose enough to match this would fire on prose — the 2026-07-17 disease); it is reading
    the authoritative live screen instead. The next test is the other half of this pair.
    """
    e = engine(screen=COLLAPSED_REPAINT)
    e.tick()
    rec = e.records.get("0ba06a0ce106")
    assert rec is None or not rec.has_armed_schedule
    assert e.sends == []


def test_live_screen_detects_what_the_malformed_transcript_cannot(monkeypatch, tmp_path):
    """REQ 1 — the engine's evidence comes from the LIVE SCREEN, not the rolling transcript.

    Recorder returns the collapsed garbage; ptyd's rendered screen returns the real grid. The engine
    must use the screen, so the banner is seen with its line boundaries intact.
    """
    from loop_engine import watcher

    real_screen = _screen(CLAUDE_LIMIT)
    monkeypatch.setattr(watcher, "read_screen", lambda sid, n=200: real_screen)
    monkeypatch.setattr(watcher, "read_tail", lambda sid, n=200: COLLAPSED_REPAINT)
    assert watcher.read_evidence("0ba06a0ce106") == real_screen

    # and when the live screen is unavailable it degrades to the tail rather than going blind
    monkeypatch.setattr(watcher, "read_screen", lambda sid, n=200: "")
    assert watcher.read_evidence("0ba06a0ce106") == COLLAPSED_REPAINT


def test_rolling_tail_where_banner_has_scrolled_out(engine):
    """REQ 1/5 — the rolling tail no longer contains the banner at fire time."""
    e = engine(screen=_screen(CLAUDE_LIMIT))
    e.tick()
    fire_at = e.records["0ba06a0ce106"].armed_send_at
    # a long rolling tail of unrelated output — the banner is gone from the window entirely, and the
    # promise is still a long way off
    e.set_screen("\n".join(f"● tool call {i} completed" for i in range(200)))
    e.t = fire_at - 60
    e.tick()
    assert e.sends == []
    assert e.records["0ba06a0ce106"].armed_send_at == fire_at, "scroll-out must not cancel it"
    e.t = fire_at
    e.set_screen("> ")
    e.tick()
    assert len(e.sends) == 1, "a scrolled-out banner must not cancel the scheduled retry"


def test_recorder_denoise_preserves_line_boundaries():
    """REQ 1 — the recorder keeps terminal rows as rows.

    \\r is an OVERWRITE of one row, not a joiner (the old .replace('\\r','') concatenated every
    revision of a progress line into one mega-line), and a boundary-less repaint is chopped rather
    than emitted as a single row.
    """
    from recorder import store

    assert store._denoise(["loading 10%\rloading 90%\rdone"]) == ["done"]
    huge = "x" * (store._REC_MAX_LINE_CHARS * 2 + 10)
    out = store._denoise([huge])
    assert len(out) == 3 and max(len(l) for l in out) <= store._REC_MAX_LINE_CHARS
    assert store._denoise(["real line one", "real line two"]) == ["real line one", "real line two"]


# ── 2026-07-17 incident: precision, ownership, pacing, attribution ────────────────────────────────
@pytest.mark.parametrize("screen", [
    pytest.param(_screen("I filed my handoff and am waiting for the auditor."), id="healthy_handoff"),
    pytest.param(_screen("The retry test asserts we back off on HTTP 429 responses.",
                         "I checked the rate limit handling and the capacity planning doc."),
                 id="agent_prose_429_rate_limit"),
    pytest.param(_screen("tests/test_backoff.py::test_429_retry PASSED",
                         "tests/test_rate_limit.py::test_overloaded_capacity PASSED",
                         "2 passed in 0.31s"),
                 id="scrolled_test_output"),
])
def test_false_positive_screens_never_fire(engine, screen):
    """REQ 7 / verification (b) — prose and test output containing '429' / 'rate limit' must NOT fire."""
    e = engine(screen=screen)
    for _ in range(5):
        e.advance(12)
        e.tick()
    assert e.sends == [], f"healthy screen nudged: {e.sends}"
    rec = e.records.get("0ba06a0ce106")
    assert rec is None or not rec.has_armed_schedule


def test_crew_worktree_pane_is_not_auto_enrolled(engine):
    """Verification (a) — a crew-owned pane is excluded from auto-enroll even WITH a real banner."""
    owned = PaneSnapshot(pane_id="6cae4f0f6c43", visual_state="idle",
                         cwd="/home/user/agent_observatory_v1/.crew-worktrees/2026-07-17_0002")
    e = engine(pane=owned, screen=_screen(CODEX_CAPACITY))
    for _ in range(3):
        e.advance(12)
        e.tick()
    assert e.sends == [], "a crew role pane is driven by its own engine — never auto-nudged"
    assert e.records == {}, "an owned pane is not even watched under auto-enroll"


def test_explicit_enrolment_overrides_ownership(engine):
    """The operator ruling allows an explicit, visible override of the ownership guard."""
    owned = PaneSnapshot(pane_id="6cae4f0f6c43", visual_state="idle",
                         cwd="/home/user/agent_observatory_v1/.crew-worktrees/2026-07-17_0002")
    cfg = EngineConfig(enabled=True, auto_enroll=True, continue_word="keep going",
                       allowed_words=("continue", "keep going"), dry_run=False,
                       enrolled_panes=frozenset({"6cae4f0f6c43"}))
    e = engine(pane=owned, screen=_screen(CODEX_CAPACITY), config=cfg)
    e.tick()
    assert "6cae4f0f6c43" in e.records, "an explicitly enrolled pane IS watched"


def test_schedule_beats_fingerprint(engine):
    """Verification (c) — a genuine capacity banner fires ONCE, then waits for the schedule even
    though the screen fingerprint keeps changing (including from the engine's own echoed word).

    Replays the live 19:21-19:24 burn: three sends in 148 seconds off a 30s/2m/5m schedule, because
    each nudge changed the screen and the busy-recovery reset wiped the pacing.
    """
    e = engine(screen=_screen(CODEX_CAPACITY))
    e.tick()                                    # arms the 30s first step
    e.advance(30)
    e.tick()
    assert len(e.sends) == 1, "first backoff send"
    first_send_at = e.t
    second_step_due = first_send_at + 120       # retry_schedule is 30s, 2m, 5m, …

    # Every subsequent tick presents a CHANGED screen — the engine's own word echoing back, the pane
    # bouncing busy→idle — exactly what re-armed the fingerprint and reset the pacing live. Ticks are
    # placed at the live incident's own cadence (sends were 74s apart) and stop before the 2m step.
    for offset, state, echo in [(5, "working", "› keep going"),
                                (39, "idle", "› keep going"),
                                (20, "idle", "› keep going keep going"),
                                (25, "idle", "› keep going"),
                                (25, "idle", "")]:
        e.advance(offset)
        e.set_state(state)
        e.set_screen(_screen(CODEX_CAPACITY, echo))
        e.tick()
    assert e.t < second_step_due, "test must probe INSIDE the backoff window"
    assert len(e.sends) == 1, (
        f"the schedule, not the fingerprint, is the pacer — got {len(e.sends)} sends in "
        f"{e.t - first_send_at + 30:.0f}s; the live incident sent 3 in 148s on this same schedule")

    # ...and once the schedule genuinely allows it, the next send does happen (the pacing is a
    # DELAY, not a silent kill — a still-broken pane must still get its retry).
    e.t = second_step_due + 1
    e.set_screen(_screen(CODEX_CAPACITY))
    e.tick()
    assert len(e.sends) == 2, "the second send must be allowed once the schedule's step has elapsed"


def test_every_incident_names_its_pattern_and_line(engine, tmp_path):
    """Verification (d) — each incident row names the matched pattern AND the exact matching line."""
    e = engine(screen=_screen(CODEX_CAPACITY))
    e.tick()
    e.advance(30)
    e.tick()
    rows = [r for r in _incident_rows(tmp_path) if r.get("verdict") in ("send", "stop")]
    assert rows, "a send must be logged"
    for row in rows:
        assert row.get("matched_pattern"), f"incident lacks matched_pattern: {row}"
        assert row.get("matched_line"), f"incident lacks matched_line: {row}"
    send = next(r for r in rows if r["verdict"] == "send")
    assert send["rule"] == "rate_limit_or_quota_pressure"
    assert "Selected model is at capacity" in send["matched_line"]
    assert "capacity" in send["matched_pattern"]


def test_schedule_lifecycle_is_auditable(engine, tmp_path):
    """REQ 4 — creation, cancellation reason and eventual send are all visible in the audit log."""
    e = engine(screen=_screen(CLAUDE_LIMIT))
    e.tick()
    e.t = e.records["0ba06a0ce106"].armed_send_at
    e.set_state("working")
    e.tick()                                     # deferred
    e.set_state("idle")
    e.advance(120)
    e.tick()                                     # fired
    events = [r.get("event") for r in _incident_rows(tmp_path) if r.get("verdict") == "event"]
    assert events.count(incidents.EVENT_SCHEDULE_ARMED) == 1
    assert events.count(incidents.EVENT_SCHEDULE_DEFERRED) == 1
    assert events.count(incidents.EVENT_SCHEDULE_FIRED) == 1
    fired = next(r for r in _incident_rows(tmp_path)
                 if r.get("event") == incidents.EVENT_SCHEDULE_FIRED)
    assert fired["word"] == "keep going" and fired["defers"] == 1


def test_dry_run_never_types(engine):
    """REQ 6 — dry-run behaviour is preserved: it models the cadence but sends nothing."""
    cfg = EngineConfig(enabled=True, auto_enroll=True, continue_word="keep going",
                       allowed_words=("continue", "keep going"), dry_run=True)
    e = engine(screen=_screen(CLAUDE_LIMIT), config=cfg)
    e.tick()
    e.t = e.records["0ba06a0ce106"].armed_send_at
    e.tick()
    assert e.sends == [], "dry_run must never deliver bytes"


def test_non_allowlisted_word_is_refused(engine):
    """REQ 6 — the allowlist boundary still holds for an armed send."""
    cfg = EngineConfig(enabled=True, auto_enroll=True, continue_word="rm -rf /",
                       allowed_words=("continue",), dry_run=False)
    e = engine(screen=_screen(CLAUDE_LIMIT), config=cfg)
    e.tick()
    # config normalisation would normally catch this; assert the engine refuses regardless
    e.t = (e.records.get("0ba06a0ce106").armed_send_at
           if e.records.get("0ba06a0ce106") and e.records["0ba06a0ce106"].armed_send_at
           else e.t + 1)
    e.tick()
    assert e.sends == []


CODEX_CAPACITY_SQUARE = "■ Selected model is at capacity. Please try a different model."


def test_codex_capacity_banner_behind_the_square_glyph_is_retried(engine, tmp_path):
    """2026-10-26: newer codex prints the capacity banner behind "■", which the rule's glyph set did
    not include — a train auditor sat idle for 2 h. It must be retried on the backoff schedule."""
    e = engine(screen=_screen(CODEX_CAPACITY_SQUARE))
    e.tick()
    e.advance(30)
    e.tick()
    rows = [r for r in _incident_rows(tmp_path) if r.get("verdict") == "send"]
    assert rows and rows[0]["rule"] == "rate_limit_or_quota_pressure"
    assert "Selected model is at capacity" in rows[0]["matched_line"]


@pytest.mark.parametrize("line", [
    "Selected model is at capacity. Please try a different model.",          # no glyph at all
    "  ◆ Selected model is at capacity. Please try a different model.",      # a future glyph
    "error: Selected model is at capacity (try again later)",                # anything before/after
])
def test_the_capacity_sentence_triggers_anywhere_on_a_line(engine, tmp_path, line):
    """Operator ruling 2026-10-26: *Selected model is at capacity* anywhere on a line triggers the
    retry — the banner glyph keeps changing, so it is no longer required."""
    e = engine(screen=_screen(line))
    e.tick()
    e.advance(30)
    e.tick()
    rows = [r for r in _incident_rows(tmp_path) if r.get("verdict") == "send"]
    assert rows and rows[0]["rule"] == "rate_limit_or_quota_pressure"

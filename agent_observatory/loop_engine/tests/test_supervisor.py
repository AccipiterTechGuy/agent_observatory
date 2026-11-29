from loop_engine import supervisor
from loop_engine.decisions import Verdict
from loop_engine.models import (EngineConfig, PaneRecord, PaneSnapshot, Rule,
                                RuleSet, compile_match_patterns)


#: The fake clock. A realistic epoch, not 1000.0: Windows' localtime() rejects timestamps that
#: small (OSError Errno 22), and the supervisor reads a banner's reset clock in LOCAL time.
T0 = 1_800_000_000.0


def _rule(name, match=(), *, action="continue", guard=(), schedule=(),
          safety_buffer=0, rel_patterns=()):
    return Rule(name=name, category="x", action=action, match=tuple(match),
                guard_visual_states=frozenset(guard), retry_schedule=tuple(schedule),
                safety_buffer_minutes=safety_buffer, relative_reset_patterns=tuple(rel_patterns),
                _compiled=compile_match_patterns(tuple(match), False))


def _ruleset():
    return RuleSet(
        always_blocking=(_rule("ab_danger", ["FATAL DANGER"], action="stop"),),
        limits=(_rule("usage_limit", ["usage limit reached"],
                      action="wait_relative_reset_then_continue",
                      rel_patterns=("resets in {duration}",), safety_buffer=3),),
        errors=(_rule("rate_limit", ["rate limit"], action="continue"),
                _rule("long_idle", action="delayed_limit_retry",
                      guard=("long_idle",), schedule=["45m", "2h"]),),
    )


def _cfg(word="continue", allowed=("continue",)):
    return EngineConfig(enabled=True, continue_word=word, allowed_words=tuple(allowed))


def _eval(pane, tail, rec=None, cfg=None, rs=None, now=T0):
    rec = rec or PaneRecord(pane_id=pane.pane_id)
    return supervisor.evaluate_pane(pane, tail, rec, cfg or _cfg(), rs or _ruleset(), now), rec


def _pane(vs="idle", dead=False, command=""):
    return PaneSnapshot(pane_id="p1", dead=dead, visual_state=vs, command=command)


# -- gates ----------------------------------------------------------------------------------------
def test_busy_pane_skipped_and_incident_reset():
    """A busy pane clears its DETECTION state — but NOT its position on the retry ladder.

    Contract changed 2026-07-18 (card: schedule beats fingerprint). This test used to assert
    retry_count == 0 here, and that zeroing was the bug: a nudge made the pane busy, the recovery
    wiped the ladder, and the next tick treated the same banner as a brand-new incident with a fresh
    first-step window — three sends in three minutes off a 30s/2m/5m schedule (2026-07-17, pane
    faba63520d67). The ladder is now reset only when a genuinely different rule takes the pane.
    """
    rec = PaneRecord(pane_id="p1", matched_rule="rate_limit", retry_count=2)
    d, rec = _eval(_pane("working"), "rate limit", rec=rec)
    assert d.verdict is Verdict.SKIP and d.reason == "busy"
    assert rec.matched_rule is None                            # detection state cleared
    assert rec.retry_count == 2                                # ladder position PRESERVED


def test_thinking_is_busy():
    d, _ = _eval(_pane("thinking"), "rate limit")
    assert d.verdict is Verdict.SKIP and d.reason == "busy"


def test_asking_pane_never_sent():
    d, _ = _eval(_pane("waiting"), "rate limit")
    assert d.verdict is Verdict.SKIP and d.reason == "asking"


def test_dead_pane_skipped():
    d, _ = _eval(_pane(dead=True), "rate limit")
    assert d.verdict is Verdict.SKIP and d.reason == "dead"


def test_unchanged_tail_skipped():
    d, _ = _eval(_pane("idle"), None)
    assert d.verdict is Verdict.SKIP and d.reason == "unchanged"


# -- matching + send ------------------------------------------------------------------------------
def test_error_text_on_idle_pane_sends():
    d, _ = _eval(_pane("idle"), "...\nError: rate limit exceeded")
    assert d.verdict is Verdict.SEND and d.rule == "rate_limit" and d.word == "continue"


def test_always_blocking_stops_never_sends():
    d, _ = _eval(_pane("idle"), "FATAL DANGER detected")
    assert d.verdict is Verdict.STOP and d.rule == "ab_danger"


def test_stale_tail_not_resent():
    rec = PaneRecord(pane_id="p1")
    tail = "Error: rate limit"
    rec.match_fingerprint = supervisor.fingerprint(tail)
    d, _ = _eval(_pane("idle"), tail, rec=rec)
    assert d.verdict is Verdict.SKIP and d.reason == "stale_tail"


def test_safety_scan_blocks_send():
    d, _ = _eval(_pane("idle"), "rate limit hit\n$ rm -rf /")
    assert d.verdict is Verdict.STOP and d.reason.startswith("safety_scan")


def test_word_not_allowlisted_refused():
    d, _ = _eval(_pane("idle"), "rate limit", cfg=_cfg(word="destroy", allowed=("continue",)))
    assert d.verdict is Verdict.STOP and d.reason == "word_not_allowlisted"


def test_native_retry_watches_not_sends():
    d, rec = _eval(_pane("idle"), "rate limit — retrying in 5s")
    assert d.verdict is Verdict.WATCH and rec.incident_state == "native_retry_active"


def test_native_retry_watch_sets_window_due_time():
    # a FROZEN retry banner must still be re-read when the observation window expires
    from loop_engine import native_retry
    d, rec = _eval(_pane("idle"), "rate limit — retrying in 5s", now=T0)
    assert d.verdict is Verdict.WATCH
    assert rec.next_retry_at == T0 + native_retry.DEFAULT_OBSERVATION_MINUTES * 60.0


def test_prompt_gate_blocks_send_even_with_error_text():
    # belt-and-suspenders: a y/N prompt on an 'idle' pane is NEVER auto-answered
    rec = PaneRecord(pane_id="p1")
    d = supervisor.evaluate_pane(_pane("idle"), "rate limit reached. Continue? [y/N]", rec,
                                 _cfg(), _ruleset(), now=T0, prompt_checker=lambda t: True)
    assert d.verdict is Verdict.SKIP and d.reason == "prompt_gate"


def test_clean_tail_resets_incident_then_next_error_sends():
    """Recovery clears the incident so a LATER error is not stuck as schedule_exhausted.

    Contract refined 2026-07-18: the ladder (retry_count) is only reset when a different rule takes
    over — that is what stops one banner walking back to step 0 forever. Here the pane has never
    actually fired, so pace_rule is unset and the next error sends normally.
    """
    rs, cfg = _ruleset(), _cfg()
    rec = PaneRecord(pane_id="p1", matched_rule="rate_limit", retry_count=1)   # already sent once
    d1 = supervisor.evaluate_pane(_pane("idle"), "all good, task complete", rec, cfg, rs, now=T0)
    assert d1.verdict is Verdict.NOOP and d1.reason == "recovered"
    assert rec.matched_rule is None                                            # incident cleared
    d2 = supervisor.evaluate_pane(_pane("idle"), "Error: rate limit", rec, cfg, rs, now=T0 + 1.0)
    assert d2.verdict is Verdict.SEND                                          # fresh incident, not exhausted
    assert rec.retry_count == 0, "no pace_rule was set, so the ladder starts fresh"


# -- limits / waits -------------------------------------------------------------------------------
def test_limit_waits_for_reset_then_sends():
    rs, cfg = _ruleset(), _cfg()
    rec = PaneRecord(pane_id="p1")
    pane = _pane("idle")
    tail = "usage limit reached — resets in 30m"
    d1 = supervisor.evaluate_pane(pane, tail, rec, cfg, rs, now=T0)
    assert d1.verdict is Verdict.WAIT
    assert rec.next_retry_at == T0 + 30 * 60 + 3 * 60      # +safety buffer
    d2 = supervisor.evaluate_pane(pane, "usage limit reached — resets in 30m\nstill",
                                  rec, cfg, rs, now=rec.next_retry_at + 1)
    assert d2.verdict is Verdict.SEND


# -- KEYWORD-ONLY: no idle/delay trigger ----------------------------------------------------------
def test_long_idle_pane_with_no_keyword_never_sends():
    # even a guard rule in the ruleset + a long_idle pane → NOOP: idleness is NOT a trigger anymore.
    rs, cfg = _ruleset(), _cfg()   # _ruleset() still contains a (now-inert) long_idle guard rule
    rec = PaneRecord(pane_id="p1")
    d = supervisor.evaluate_pane(_pane("long_idle"), "quiet output, nothing on screen", rec, cfg, rs, now=T0)
    assert d.verdict is Verdict.NOOP and rec.matched_rule is None


def test_wait_rule_without_reset_waits_long_never_immediate():
    # the live incident: quota text matched but NO "resets in ..." on screen → must WAIT long, NOT fire
    rs, cfg = _ruleset(), _cfg()
    rec = PaneRecord(pane_id="p1")
    d = supervisor.evaluate_pane(_pane("idle"), "usage limit reached. please upgrade.", rec, cfg, rs, now=T0)
    assert d.verdict is Verdict.WAIT
    assert rec.next_retry_at == T0 + supervisor.DEFAULT_RESET_FALLBACK_S   # long fallback, not now


def test_bracket_menu_skipped_even_with_error_text():
    # antigravity's "[1] Good [2] Fine [3] Bad" menu must be a no-send even though 'rate limit' matches
    d, _ = _eval(_pane("idle"), "rate limit hit\n[1] Good  [2] Fine  [3] Bad  [0] Skip\n? for shortcuts")
    assert d.verdict is Verdict.SKIP and d.reason == "prompt_gate"


def test_incident_repro_quota_plus_feedback_menu_never_sends():
    # exact shape from the live burn: lingering quota text + a feedback menu → SKIP, no send
    d, _ = _eval(_pane("idle"),
                 "Individual quota reached. Resets in 2h.\n[1] Good  [2] Fine  [3] Bad  [0] Skip")
    assert d.verdict is Verdict.SKIP and d.reason == "prompt_gate"


# -- agy survey-over-banner quirk (cli_quirks; incident 2026-07-29_0001) ---------------------------
_AGY_SURVEY = ("usage limit reached. resets in 2h.\n"
               "Error ID: 95461d4a-c3d1-4fe8-a2be-d60723785776-7\n"
               " How's the CLI experience so far? Help us improve:\n"
               " [1] Good  [2] Fine  [3] Bad  [0] Skip")


def test_agy_arms_reset_schedule_behind_its_feedback_survey():
    """agy stacks a rating survey on its own quota banner. The banner must still be READ.

    The live failure: the prompt gate returned skip ABOVE trigger matching, so the auditor pane of
    train run 2026-07-29_0001 sat past its own reset for 68 minutes with nothing armed.
    """
    d, rec = _eval(_pane("idle", command="agy"), _AGY_SURVEY)
    assert d.verdict is Verdict.WAIT
    assert d.reason == "armed_through_prompt:prompt_gate"
    assert rec.armed_rule == "usage_limit"
    assert rec.armed_send_at == T0 + 2 * 3600 + 3 * 60      # reset + safety buffer
    assert rec.matched_rule == "usage_limit"
    assert rec.match_fingerprint is None       # only a real SEND may advance the anti-retrigger id


def test_agy_arming_is_not_sending_while_the_survey_is_up():
    # the promise comes due, the survey is STILL on screen → deferred, never typed into
    _, rec = _eval(_pane("idle", command="agy"), _AGY_SURVEY)
    due = rec.armed_send_at
    d2 = supervisor.evaluate_pane(_pane("idle", command="agy"), _AGY_SURVEY, rec,
                                  _cfg(), _ruleset(), now=due + 1)
    assert d2.verdict is Verdict.WAIT and d2.reason == "armed_deferred"
    assert rec.has_armed_schedule and rec.armed_defers == 1


def test_agy_armed_promise_fires_once_the_survey_clears():
    _, rec = _eval(_pane("idle", command="agy"), _AGY_SURVEY)
    due = rec.armed_send_at
    d2 = supervisor.evaluate_pane(_pane("idle", command="agy"),
                                  "usage limit reached. resets in 2h.\n> ", rec,
                                  _cfg(), _ruleset(), now=due + 1)
    assert d2.verdict is Verdict.SEND and d2.reason == "armed_schedule"


def test_non_agy_pane_still_plain_skips_at_the_prompt_gate():
    # the quirk is per-CLI: no other runtime gets to read past the gate
    for cmd in ("claude", "codex", "grok", "opencode", ""):
        d, rec = _eval(_pane("idle", command=cmd), _AGY_SURVEY)
        assert d.verdict is Verdict.SKIP and d.reason == "prompt_gate", cmd
        assert not rec.has_armed_schedule, cmd


def test_agy_without_a_reset_clock_on_screen_arms_nothing():
    # no parseable reset behind the survey → no promise to make, just the plain skip
    d, rec = _eval(_pane("idle", command="agy"),
                   "usage limit reached. please upgrade.\n [1] Good  [2] Fine  [0] Skip")
    assert d.verdict is Verdict.SKIP and d.reason == "prompt_gate"
    assert not rec.has_armed_schedule


def test_agy_error_rule_behind_a_prompt_arms_nothing():
    # ERROR rules carry no reset clock — they wait for the prompt to clear like everyone else
    d, rec = _eval(_pane("idle", command="agy"),
                   "rate limit\n [1] Good  [2] Fine  [3] Bad  [0] Skip")
    assert d.verdict is Verdict.SKIP and d.reason == "prompt_gate"
    assert not rec.has_armed_schedule


def test_short_idle_alone_does_nothing():
    d, _ = _eval(_pane("idle"), "just some normal finished output, nothing wrong")
    assert d.verdict is Verdict.NOOP


def test_blank_idle_screen_never_sends():
    # a bare idle pane with a blank/whitespace screen has no keyword → NOOP (the token-burn target)
    d, _ = _eval(_pane("idle"), "   \n   \n  ")
    assert d.verdict is Verdict.NOOP


def test_keyword_only_in_old_scrollback_does_not_fire():
    # the live incident: an agent MENTIONED 'rate limit' far up the tail; the current screen is clean
    # prose → must NOT nudge. Only the last MATCH_WINDOW_LINES count.
    old = "\n".join(["rate limit was discussed here long ago"] + [f"filler {i}" for i in range(40)])
    tail = old + "\n" + "\n".join(["all good now", "audit summary — nothing wrong", "standing by"])
    d, _ = _eval(_pane("idle"), tail)
    assert d.verdict is Verdict.NOOP


def test_keyword_on_current_screen_still_fires():
    # regression guard: a real error keyword in the last lines DOES still trigger
    tail = "\n".join([f"filler {i}" for i in range(30)] + ["Error: rate limit exceeded"])
    d, _ = _eval(_pane("idle"), tail)
    assert d.verdict is Verdict.SEND


# -- exhaustion / loop protection -----------------------------------------------------------------
def test_exhaustion_stops():
    rec = PaneRecord(pane_id="p1", matched_rule="rate_limit", retry_count=1)  # continue → max 1
    d, _ = _eval(_pane("idle"), "rate limit", rec=rec)
    assert d.verdict is Verdict.STOP and d.reason == "schedule_exhausted"


def test_loop_protection_stops():
    rec = PaneRecord(pane_id="p1", matched_rule="rate_limit",
                     recent_fires=(T0 - 1.0, T0 - 0.5, T0))
    d, _ = _eval(_pane("idle"), "rate limit", rec=rec, now=T0)
    assert d.verdict is Verdict.STOP and d.reason == "loop_protection"


def test_send_cap_stops_immune_to_resets():
    # the dumb absolute ceiling — even a fresh incident can't get past it
    from loop_engine import scheduler
    rec = PaneRecord(pane_id="p1", matched_rule="rate_limit",
                     total_sends=scheduler.MAX_TOTAL_SENDS_PER_PANE)
    d, _ = _eval(_pane("idle"), "Error: rate limit", rec=rec)
    assert d.verdict is Verdict.STOP and d.reason == "send_cap"


# -- tick_once ------------------------------------------------------------------------------------
def test_tick_once_multiplexes_panes():
    rs, cfg = _ruleset(), _cfg()
    panes = [PaneSnapshot("a", visual_state="idle"),
             PaneSnapshot("b", visual_state="working"),
             PaneSnapshot("c", visual_state="idle")]
    tails = {"a": "rate limit", "b": "rate limit", "c": "all good"}
    records: dict = {}
    out = {d.pane_id: d for d in supervisor.tick_once(panes, tails, records, cfg, rs, T0)}
    assert out["a"].verdict is Verdict.SEND
    assert out["b"].verdict is Verdict.SKIP      # busy
    assert out["c"].verdict is Verdict.NOOP
    assert set(records) == {"a", "b", "c"}       # a record exists per pane

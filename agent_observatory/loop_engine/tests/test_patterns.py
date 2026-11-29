import textwrap

from loop_engine import patterns
from loop_engine.models import ACTION_ALLOWLIST


def _write_rules(tmp_path, error_body):
    (tmp_path / "ALWAYS_BLOCKING.md").write_text("# ab\n", encoding="utf-8")
    (tmp_path / "CLI_LIMIT_PATTERNS.md").write_text("# limits\n", encoding="utf-8")
    (tmp_path / "CLI_ERROR_PATTERNS.md").write_text(error_body, encoding="utf-8")
    return tmp_path


def test_loads_real_ruleset():
    rs = patterns.load_ruleset()
    assert rs.always_blocking and rs.limits and rs.errors
    assert all(r.action in ACTION_ALLOWLIST for r in rs)
    # KEYWORD-ONLY: every loaded rule has a match list and there are NO guard rules
    assert all(r.match and not r.is_guard for r in rs)
    assert rs.by_name("pane_long_idle") is None   # the old idle-timer guard is gone


def test_invalid_action_skipped(tmp_path):
    body = textwrap.dedent("""
    ```yaml
    - name: bad_action
      category: x
      match: [boom]
      action: nuke_everything
      message: m
    ```
    ```yaml
    - name: good
      category: x
      match: [boom]
      action: continue
      message: m
    ```
    """)
    rs = patterns.load_ruleset(_write_rules(tmp_path, body))
    names = [r.name for r in rs.errors]
    assert "good" in names and "bad_action" not in names


def test_any_guard_rule_is_rejected_keyword_only(tmp_path):
    # KEYWORD-ONLY: a rule with ANY guard block (idle timer / visual_state / old keys) is rejected,
    # so the engine can never again get a non-keyword trigger.
    body = textwrap.dedent("""
    ```yaml
    - name: idle_guard
      category: x
      guard: {visual_state_in: [long_idle]}
      action: continue
      message: m
    ```
    ```yaml
    - name: match_plus_guard
      category: x
      match: [boom]
      guard: {visual_state_in: [idle]}
      action: continue
      message: m
    ```
    ```yaml
    - name: old_timer_guard
      category: x
      guard: {last_output_age_seconds: "> 900"}
      action: continue
      message: m
    ```
    """)
    rs = patterns.load_ruleset(_write_rules(tmp_path, body))
    assert rs.by_name("idle_guard") is None
    assert rs.by_name("match_plus_guard") is None
    assert rs.by_name("old_timer_guard") is None


def test_network_rule_matches_error_signatures_not_prose():
    # the 07-05 offender: bare 'timeout'/'network error' in an auditor's PROSE must NOT match; only
    # error-specific signatures do.
    rs = patterns.load_ruleset()
    net = rs.by_name("network_or_timeout_error")
    assert net is not None
    assert not net.text_matches("re-ran the test; shell command has a 30s timeout and network error handling is fine")
    assert not net.text_matches("Stopping here and waiting for the engine per the turn protocol")
    assert net.text_matches("Error: ETIMEDOUT connecting to api")
    assert net.text_matches("request timed out after 30s")
    assert net.text_matches("socket hang up")
    assert net.text_matches("connection refused")


def test_rule_without_match_is_rejected(tmp_path):
    body = textwrap.dedent("""
    ```yaml
    - name: no_match
      category: x
      action: continue
      message: m
    ```
    """)
    rs = patterns.load_ruleset(_write_rules(tmp_path, body))
    assert rs.by_name("no_match") is None


def test_malformed_safety_buffer_skipped_not_crash(tmp_path):
    body = textwrap.dedent("""
    ```yaml
    - name: badbuf
      category: x
      match: [boom]
      action: continue
      safety_buffer_minutes: {a: 1}
      message: m
    ```
    """)
    # a mapping in safety_buffer_minutes raises TypeError on int() — must warn+skip, not crash load
    rs = patterns.load_ruleset(_write_rules(tmp_path, body))
    assert rs.by_name("badbuf") is None


def test_bad_regex_skipped(tmp_path):
    body = textwrap.dedent("""
    ```yaml
    - name: badregex
      category: x
      match: ['(unclosed']
      regex: true
      action: continue
      message: m
    ```
    """)
    rs = patterns.load_ruleset(_write_rules(tmp_path, body))
    assert rs.by_name("badregex") is None

from loop_engine import matcher
from loop_engine.models import Rule, RuleSet, compile_match_patterns


def _r(name, match, *, regex=False, mode="any", action="continue", guard=None):
    return Rule(name=name, category="x", action=action, match=tuple(match),
                match_mode=mode, regex=regex,
                guard_visual_states=frozenset(guard or ()),
                _compiled=compile_match_patterns(tuple(match), regex))


def test_case_insensitive_substring():
    r = _r("e", ["Rate Limit"])
    assert r.text_matches("got a RATE LIMIT here")
    assert not r.text_matches("all good")


def test_match_mode_all():
    r = _r("e", ["foo", "bar"], mode="all")
    assert r.text_matches("foo then bar")
    assert not r.text_matches("only foo")


def test_regex_rule():
    r = _r("e", [r"5\d\d error"], regex=True)
    assert r.text_matches("got 503 error")
    assert not r.text_matches("got 200 ok")


def test_precedence_always_blocking_then_limit_then_error():
    rs = RuleSet(
        always_blocking=(_r("ab", ["danger"], action="stop"),),
        limits=(_r("lim", ["quota"]),),
        errors=(_r("err", ["quota"]),),   # same word as limit; limit must win
    )
    assert matcher.match_text(rs, "danger and quota").name == "ab"
    assert matcher.match_text(rs, "quota exceeded").name == "lim"   # limit before error


def test_guard_match_visual_state():
    rs = RuleSet(errors=(_r("idle_rule", [], guard=["long_idle"]),))
    assert matcher.match_guard(rs, "long_idle").name == "idle_rule"
    assert matcher.match_guard(rs, "idle") is None       # rule only fires on long_idle
    assert matcher.match_text(rs, "anything") is None     # guard rule has no text

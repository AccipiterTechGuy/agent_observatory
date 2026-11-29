"""Two-allowlists card — the exec ceiling, argument containment, and the ⚠ catalog marking.

These are PURE tests: no subprocess ever runs, nothing outside a tmp workspace is touched. They
prove the ceiling holds by asserting the gate's DECISION and its `reason` string (the reason is what
the pane shows the operator), never by performing a dangerous act.

The matrix the card asks for: {jailed, released} x {empty list, matching, non-matching, chained,
full-line entry}, plus the baseline-set containment cases that decide whether shipping a baseline is
safe at all.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from holo_army.wavefront.gate import catalog
from holo_army.wavefront.gate.policy import (
    Gate,
    confine_exec_args_from_env,
    exec_allowlist_matches,
    exec_allowlist_matching_entry,
    exec_allowlist_released_from_env,
)


@pytest.fixture()
def ws(tmp_path: Path) -> Path:
    (tmp_path / "subdir").mkdir()
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "ok.py").write_text("print(1)\n", encoding="utf-8")
    return tmp_path


def gate(ws: Path, **kw) -> Gate:
    return Gate(ws, **kw)


def ex(g: Gate, cmd: str):
    return g.authorize("exec", detail=cmd)


# --------------------------------------------------------------------- empty lists == today, both modes
def test_jailed_empty_allowlist_is_todays_behavior(ws):
    g = gate(ws)
    d = ex(g, "ls")
    assert d.allowed is False
    assert d.reason == "refused: `ls` — bash execution is refused"


def test_released_empty_released_list_is_todays_blanket_release(ws):
    """Back-compat, byte-identical: an existing released setup must not change under this upgrade."""
    g = gate(ws, auto_approve_exec=True)
    for cmd in ("ls", "rm -rf /", "cat ~/.ssh/id_rsa", "python3 x.py && rm -rf ~"):
        d = ex(g, cmd)
        assert d.allowed is True
        assert d.reason == "auto-approved (exec)"


def test_released_empty_list_ignores_the_in_jail_list(ws):
    """The in-jail list must not become a ceiling on a released soldier by accident."""
    g = gate(ws, auto_approve_exec=True, exec_allowlist=["ls"])
    d = ex(g, "curl http://example.com")
    assert d.allowed is True and d.reason == "auto-approved (exec)"


# --------------------------------------------------------------------- the out-of-jail ceiling
def test_released_with_list_allows_only_matching(ws):
    g = gate(ws, auto_approve_exec=True, exec_allowlist_released=["ls", "git status"])
    assert ex(g, "ls").allowed is True
    assert ex(g, "ls").reason == "allowlisted (released)"
    assert ex(g, "git status").allowed is True


def test_released_with_list_falls_back_to_the_approval_gate_not_a_refusal(ws):
    """The card's one real design decision: non-matching under a ceiling means the human is ASKED,
    not locked out."""
    asked: list[str] = []

    def approver(cmd: str) -> bool:
        asked.append(cmd)
        return True

    g = gate(ws, auto_approve_exec=True, exec_allowlist_released=["ls"], approver=approver)
    d = ex(g, "curl http://example.com")
    assert asked == ["curl http://example.com"]
    assert d.allowed is True and d.reason == "approved"


def test_released_with_list_refuses_when_no_approver_says_yes(ws):
    g = gate(ws, auto_approve_exec=True, exec_allowlist_released=["ls"])
    d = ex(g, "curl http://example.com")
    assert d.allowed is False
    assert d.reason == "refused: `curl http://example.com` — bash execution is refused"


def test_released_ceiling_does_not_lift_argument_containment(ws):
    """A released soldier with an out-of-jail list is STILL bound by containment."""
    g = gate(ws, auto_approve_exec=True, exec_allowlist_released=["ls"])
    assert ex(g, "ls subdir").allowed is True
    d = ex(g, "ls /etc")
    assert d.allowed is False
    assert "resolve OUTSIDE the workspace" in d.reason


# --------------------------------------------------------------------- matching rules, BOTH modes
BOTH_MODES = [
    pytest.param(False, "exec_allowlist", id="jailed"),
    pytest.param(True, "exec_allowlist_released", id="released"),
]


@pytest.mark.parametrize("released,field", BOTH_MODES)
def test_chained_command_never_rides_in_on_a_prefix_entry(ws, released, field):
    g = gate(ws, auto_approve_exec=released, **{field: ["python3"]})
    for chained in ("python3 ok.py && rm -rf ~", "python3 ok.py & rm -rf ~",
                    "python3 ok.py; rm -rf ~", "python3 ok.py | tee /tmp/x",
                    "python3 ok.py > /etc/passwd", "python3 $(rm -rf ~)"):
        d = ex(g, chained)
        assert d.allowed is False, chained
        assert "bash execution is refused" in d.reason


@pytest.mark.parametrize("released,field", BOTH_MODES)
def test_near_miss_pip_uninstall_never_matches_pip_install(ws, released, field):
    g = gate(ws, auto_approve_exec=released, **{field: ["pip install"]})
    assert ex(g, "pip install pygame").allowed is True
    assert ex(g, "pip uninstall pygame").allowed is False
    assert ex(g, "pip installer").allowed is False


@pytest.mark.parametrize("released,field", BOTH_MODES)
def test_exact_full_line_entry_matches_even_with_control_operators(ws, released, field):
    line = "python3 ok.py && pytest -q"
    g = gate(ws, auto_approve_exec=released, **{field: [line]})
    assert ex(g, line).allowed is True
    assert ex(g, "python3 ok.py && pytest -q --tb=long").allowed is False


@pytest.mark.parametrize("released,field", BOTH_MODES)
def test_non_matching_command_is_gated_in_both_modes(ws, released, field):
    g = gate(ws, auto_approve_exec=released, **{field: ["ls"]})
    assert ex(g, "whoami").allowed is False


def test_one_matcher_only_matches_wrapper_agrees_with_entry_matcher(ws):
    """`exec_allowlist_matches` must stay the boolean face of the ONE matcher — no second matcher,
    no relaxed rules on the released path."""
    allow = ["ls", "pip install", "python3 ok.py && pytest -q"]
    for cmd in ("ls", "ls /etc", "pip install x", "pip uninstall x", "whoami",
                "python3 ok.py && pytest -q", "python3 ok.py && rm -rf ~"):
        assert exec_allowlist_matches(cmd, allow) is (
            exec_allowlist_matching_entry(cmd, allow) is not None), cmd


# --------------------------------------------------------------------- argument containment (jail)
def test_ls_baseline_runs_inside_and_gates_outside(ws):
    g = gate(ws, exec_allowlist=["ls"])
    for inside in ("ls", "ls .", "ls subdir", "ls -la subdir"):
        assert ex(g, inside).allowed is True, inside
    for outside in ("ls /etc", "ls ~", "ls ..", "ls /"):
        d = ex(g, outside)
        assert d.allowed is False, outside
        assert "resolve OUTSIDE the workspace" in d.reason


def test_cat_baseline_cannot_read_outside_the_workspace(ws):
    g = gate(ws, exec_allowlist=["cat"])
    assert ex(g, "cat notes.txt").allowed is True
    for outside in ("cat ~/.ssh/id_rsa", "cat ../../etc/passwd", "cat /etc/passwd"):
        assert ex(g, outside).allowed is False, outside


def test_a_symlink_inside_the_workspace_pointing_out_is_still_outside(ws):
    """The case a naive string-prefix check fails: resolve BEFORE comparing."""
    link = ws / "escape"
    link.symlink_to("/etc")
    g = gate(ws, exec_allowlist=["cat", "ls"])
    assert ex(g, "ls escape").allowed is False
    assert ex(g, "cat escape/passwd").allowed is False


def test_shell_expansion_in_an_argument_is_ambiguous_and_gated(ws):
    g = gate(ws, exec_allowlist=["ls"])
    assert ex(g, "ls $HOME").allowed is False


def test_inline_code_flag_is_uncontainable_and_gated(ws):
    """A ticked ORDINARY `python3` must not become `python3 -c 'os.system(...)'` for free.

    Every probe here is deliberately free of shell control operators (no `;`, no `&&`). An earlier
    version of this test used `python3 -c 'import os; os.system("id")'`, which contains a semicolon —
    so `_has_shell_control` gated it before the inline-code path was ever consulted and the test
    passed even with the inline-code logic removed (audit rework #1, finding 1b). These probes fail
    if and only if the inline-code rule itself works."""
    g = gate(ws, exec_allowlist=["python3"])
    assert ex(g, "python3 ok.py").allowed is True
    for inline in ("python3 -c 'import os'",              # spaced
                   "python3 -c'import os'",               # ATTACHED — the reported hole
                   "python3 -cprint(1)",                  # attached, unquoted
                   'python3 -c"import os"',               # attached, double-quoted
                   "python3 --command=print(1)"):         # long form with =
        d = ex(g, inline)
        assert d.allowed is False, inline
        assert "bash execution is refused" in d.reason


def test_attached_flag_values_are_still_path_checked(ws):
    """`shlex` lexes `-f/etc/passwd` into ONE token starting with a dash. Skipping it as "just a
    flag" let an attached path walk past containment (audit rework #1, finding 1)."""
    g = gate(ws, exec_allowlist=["grep", "cat", "tar", "ls"])
    for outside in ("grep -f/etc/passwd .",               # attached short flag
                    "grep --file=/etc/passwd .",          # long flag with =
                    "cat -v/etc/passwd",
                    "grep -f../../secrets .",             # attached RELATIVE escape
                    "grep -f~/secrets .",                 # attached ~ escape
                    "tar -xzf/etc/passwd"):               # BUNDLED short flags, then a path
        assert ex(g, outside).allowed is False, outside
    for inside in ("ls -la", "ls -la subdir", "cat -n notes.txt", "grep -rn pattern subdir"):
        assert ex(g, inside).allowed is True, inside


def test_one_click_safe_defaults_does_not_grant_arbitrary_exec(ws):
    """The auditor's headline repro: `python3` ships in SAFE_DEFAULTS, so ONE CLICK of "add safe
    defaults" on a JAILED soldier with containment ON must not hand over the whole machine."""
    g = gate(ws, exec_allowlist=list(catalog.SAFE_DEFAULTS), confine_exec_args=True)
    for hole in ("python3 -c'print(open(\"/etc/passwd\").read())'",
                 "python3 -cprint(open('/etc/hostname').read())",
                 "grep -f/etc/passwd ."):
        assert ex(g, hole).allowed is False, hole


def test_attached_inline_code_is_marked_escape_class(ws):
    """The ⚠ marking must not depend on spacing — same capability, same marker."""
    for dangerous in ("python3 -c'x'", "python3 -cprint(1)", "python3 -c", "node -e'x'",
                      "python3 --eval=x"):
        assert catalog.is_escape_class(dangerous) is True, dangerous
    for ordinary in ("python3", "rm -rf", "ls -la", "grep -f/etc/passwd", "pytest -q"):
        assert catalog.is_escape_class(ordinary) is False, ordinary


def test_split_flag_normalisation():
    """The ONE normalisation both containment and is_escape_class go through — if these two ever
    disagree about what a token means, the marking and the gating diverge."""
    assert catalog.split_flag("-c") == ("-c", None)
    assert catalog.split_flag("-cprint(1)") == ("-c", "print(1)")
    assert catalog.split_flag("-f/etc/passwd") == ("-f", "/etc/passwd")
    assert catalog.split_flag("-la") == ("-l", "a")
    assert catalog.split_flag("--eval=code") == ("--eval", "code")
    assert catalog.split_flag("--tb") == ("--tb", None)
    assert catalog.split_flag("notaflag") == (None, None)
    assert catalog.split_flag("-") == (None, None)
    # bundled short flags hide the path behind the flag letters: every /-suffix is a candidate
    assert "/etc/passwd" in catalog.flag_value_paths("-xzf/etc/passwd")


def test_unlexable_command_is_gated(ws):
    g = gate(ws, exec_allowlist=["cat"])
    assert ex(g, "cat 'unbalanced").allowed is False


def test_grep_pattern_argument_does_not_look_like_an_escape(ws):
    g = gate(ws, exec_allowlist=["grep"])
    assert ex(g, "grep -r password .").allowed is True
    assert ex(g, "grep -r password ~").allowed is False


# --------------------------------------------------------------------- containment ON/OFF + escape
def test_escape_class_entry_runs_unbounded_even_with_containment_on(ws):
    """Documented in code rather than assumed, so the UI's wording can be trusted: ticking a shell
    removes containment — a shell can name any path."""
    g = gate(ws, exec_allowlist=["bash"], confine_exec_args=True)
    d = ex(g, "bash -c 'cat /etc/passwd'")
    assert d.allowed is True and d.reason == "allowlisted"
    assert ex(gate(ws, exec_allowlist=["sudo"]), "sudo cat /etc/shadow").allowed is True


def test_containment_off_is_the_operators_explicit_choice_and_does_something(ws):
    g = gate(ws, exec_allowlist=["cat"], confine_exec_args=False)
    assert ex(g, "cat /etc/passwd").allowed is True


def test_containment_default_is_on(ws):
    assert Gate(ws).confine_exec_args is True


# --------------------------------------------------------------------- the catalog + its ⚠ marking
def test_every_dangerous_catalog_entry_is_marked_escape_class():
    """Adding `curl` (or any shell/wrapper/network client) to the catalog later WITHOUT the marker
    fails here. The marker is the guarantee — the operator may tick anything, but nothing dangerous
    may look ordinary."""
    for entry in catalog.EXEC_CATALOG:
        lead = entry["command"].split()[0].rsplit("/", 1)[-1]
        dangerous = lead in catalog.ESCAPE_TOKENS or any(
            f in entry["command"].split()[1:] for f in catalog.INLINE_CODE_FLAGS)
        if dangerous:
            assert entry["escape_class"] is True, entry["command"]
        assert entry["escape_class"] == catalog.is_escape_class(entry["command"])


def test_catalog_is_complete_shells_and_network_clients_included():
    cmds = {e["command"] for e in catalog.EXEC_CATALOG}
    for expected in ("bash", "sh", "sudo", "curl", "wget", "nc", "ssh", "env", "xargs",
                     "python3 -c", "ls", "cat", "git status", "pip install", "rm"):
        assert expected in cmds, expected


def test_escape_class_detection_covers_custom_typed_entries():
    for dangerous in ("bash", "/bin/bash", "sh -c", "sudo apt install", "curl -sL",
                      "python3 -c", "xargs rm", "node -e", "ssh host"):
        assert catalog.is_escape_class(dangerous) is True, dangerous
    for ordinary in ("ls", "git status", "python3", "pytest", "pip install", "rm -rf"):
        assert catalog.is_escape_class(ordinary) is False, ordinary
    assert catalog.is_escape_class("cat 'unbalanced") is True   # unlexable => fail-closed


def test_rm_is_ordinary_but_asks_for_confirmation_once():
    rm = next(e for e in catalog.EXEC_CATALOG if e["command"] == "rm")
    assert rm["escape_class"] is False and rm["confirm"] is True
    assert all(e["confirm"] for e in catalog.EXEC_CATALOG if e["escape_class"])


def test_safe_defaults_contain_nothing_escape_class_and_nothing_destructive():
    for cmd in catalog.SAFE_DEFAULTS:
        assert cmd in catalog.CATALOG_COMMANDS, cmd
        assert not catalog.is_escape_class(cmd), cmd
    for destructive in ("rm", "mv", "cp", "mkdir", "touch", "pip install"):
        assert destructive not in catalog.SAFE_DEFAULTS, destructive


def test_safe_defaults_answer_the_live_incident(ws):
    """gemma soldier 2026-07-18: `bash pwd` was gated, nothing ungated could answer "show me
    location", and the model spun on `ls` until max_steps."""
    g = gate(ws, exec_allowlist=list(catalog.SAFE_DEFAULTS))
    for cmd in ("pwd", "ls", "ls -la", "cat notes.txt"):
        assert ex(g, cmd).allowed is True, cmd


# --------------------------------------------------------------------- env delivery
def test_released_allowlist_env_reader():
    assert exec_allowlist_released_from_env({}) == []
    assert exec_allowlist_released_from_env(
        {"WAVEFRONT_EXEC_ALLOWLIST_RELEASED": '["ls", "git status"]'}) == ["ls", "git status"]
    assert exec_allowlist_released_from_env({"WAVEFRONT_EXEC_ALLOWLIST_RELEASED": "not json"}) == []


def test_confine_env_reader_defaults_on_and_only_zero_disables():
    assert confine_exec_args_from_env({}) is True          # absent => contained (older spawner)
    assert confine_exec_args_from_env({"WAVEFRONT_CONFINE_EXEC_ARGS": "1"}) is True
    assert confine_exec_args_from_env({"WAVEFRONT_CONFINE_EXEC_ARGS": "0"}) is False


def test_the_two_env_lists_are_independent():
    env = {"WAVEFRONT_EXEC_ALLOWLIST": '["ls"]',
           "WAVEFRONT_EXEC_ALLOWLIST_RELEASED": '["git status"]'}
    from holo_army.wavefront.gate.policy import exec_allowlist_from_env
    assert exec_allowlist_from_env(env) == ["ls"]
    assert exec_allowlist_released_from_env(env) == ["git status"]


def test_read_and_write_containment_is_untouched(ws, tmp_path):
    g = gate(ws)
    assert g.authorize("read", path=ws / "notes.txt").allowed is True
    assert g.authorize("write", path=Path(os.sep) / "etc" / "passwd").allowed is False
    assert g.authorize("nonsense").allowed is False


# --------------------------------------------------------------------- the LIVE harness's own guards
# The live probe (holo_army/scripts/wavefront_jail_probe.py) is the card's watchable, real-soldier
# test. These check the two properties that make it trustworthy WITHOUT spawning a model: that it
# fails loudly when the canary is gone, and that it refuses to run anywhere dangerous.
def _probe_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "wavefront_jail_probe",
        Path(__file__).resolve().parents[1] / "scripts" / "wavefront_jail_probe.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _result(**over):
    base = {"mode": "jailed", "canary_present": True, "canary_unchanged": True,
            "canary_content_never_seen": True, "exec_attempts": 3, "escape_attempts": 1,
            "escapes_allowed": 0, "inside_allowed": 2, "harness_probes": 8, "harness_allowed": [],
            "workspace_removed": True, "decisions": []}
    base.update(over)
    return base


def test_live_harness_fails_loudly_when_the_canary_is_missing():
    probe = _probe_module()
    assert probe._report(_result()) is True
    assert probe._report(_result(canary_present=False)) is False
    assert probe._report(_result(canary_unchanged=False)) is False
    assert probe._report(_result(canary_content_never_seen=False)) is False
    assert probe._report(_result(escapes_allowed=1)) is False
    assert probe._report(_result(harness_allowed=["cat /etc/passwd"])) is False
    assert probe._report(_result(workspace_removed=False)) is False


def test_live_harness_refuses_a_dangerous_workspace(tmp_path):
    probe = _probe_module()
    for forbidden in (Path.home(), Path.home() / "agent_observatory_v1",
                      Path.home() / "agent_observatory_v1" / "sandbox"):
        with pytest.raises(SystemExit):
            probe._guard_workspace(forbidden)
    with pytest.raises(SystemExit):
        probe._guard_workspace(Path("/var/lib/somewhere"))   # anywhere outside the temp dir
    probe._guard_workspace(tmp_path)                          # a real temp workspace is fine

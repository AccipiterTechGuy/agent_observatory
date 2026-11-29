"""The three harnesses may not drift from the canonical journey — card acceptance item 8a.

WHAT THIS GUARDS. Before ``chat_history/journey.py`` existed, each harness defined its own steps
and the two that mattered proved DIFFERENT things: the offline corpus rig carried the tool/code
journey but could not express a multi-line submission, and the live matrix carried the multi-line
submission but never invoked a tool. Both were green while a multi-line send fabricated hundreds
of user turns on a live qwen pane — the step that produces it lived in one harness and the sweep
depth that amplifies it lived in the other.

So the union is data now, in one place, and these tests assert that:

  * every harness's steps are drawn FROM the journey, by key, not restated;
  * the subsets are honest about what they do not cover;
  * ``SMOKE_SUBSET`` is visibly insufficient for the card's completeness bar, so nobody can read
    a green smoke matrix as ``LIVE TEST STATUS: COMPLETE``;
  * the steps no harness runs yet are NAMED, so the gap is a fact in the tree.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

from chat_history import journey
from observatory import config

_OBS = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def rig():
    spec = importlib.util.spec_from_file_location(
        "cli_shape_rig_journey", _OBS / "scripts" / "cli_shape_rig.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop(spec.name, None)


def test_every_journey_step_has_a_unique_key_and_a_known_door():
    keys = [s.key for s in journey.JOURNEY]
    assert len(keys) == len(set(keys)), f"duplicate step keys: {keys}"
    doors = {"sendbox", "terminal", "paste", "meta_enter", "lifecycle"}
    for s in journey.JOURNEY:
        assert s.door in doors, f"{s.key}: unknown door {s.door!r}"
        assert s.proves, f"{s.key}: a step that proves no invariant does not belong in the journey"
        if s.door == "lifecycle":
            assert s.text == "", f"{s.key}: a lifecycle step submits nothing"
        else:
            assert s.text, f"{s.key}: a submitting step needs text"


def test_the_corpus_rigs_protocol_is_the_journeys_rig_subset(rig):
    """The rig's own PROTOCOL must BE the subset, step for step — same keys, same order, same
    text. A rig that quietly re-words a step is replaying a protocol its corpora never saw."""
    assert [s.key for s in rig.PROTOCOL] == list(journey.RIG_SUBSET)
    for shipped, canonical in zip(rig.PROTOCOL, journey.subset(journey.RIG_SUBSET)):
        assert shipped.text == canonical.text, (
            f"{shipped.key}: the rig sends {shipped.text!r} but the journey says "
            f"{canonical.text!r} — the packed corpora were collected against one of these")
        assert shipped.door == ("sendbox" if canonical.door == "sendbox" else "terminal")


@pytest.fixture(scope="module")
def live_matrix():
    spec = importlib.util.spec_from_file_location(
        "live_matrix_journey", _OBS / "scripts" / "live_matrix.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop(spec.name, None)


def test_the_live_smoke_matrix_takes_its_texts_from_the_journey(live_matrix):
    """DERIVED, not restated. The driver must READ the canonical steps, so a change to the
    journey moves the live probe with it; a copied literal silently forks the protocol, which is
    exactly how the two harnesses came to test different strings."""
    me = journey.step("meta_enter")
    assert live_matrix.ME_LINE_ONE + "\n" + live_matrix.ME_LINE_TWO == me.text
    assert live_matrix.ME_TOKEN and live_matrix.ME_TOKEN in live_matrix.ME_LINE_ONE
    assert live_matrix.PASTE_TEXT == journey.step("multiline").text
    assert "\n" in live_matrix.PASTE_TEXT, "the multiline step must actually be multi-line"
    # And the driver may not have grown past the smoke tier without the card being re-read.
    assert len(journey.SMOKE_SUBSET) == 4


def test_the_smoke_subset_cannot_satisfy_the_cards_completeness_bar():
    """THE POINT OF THE CLAUSE, executed rather than asserted in prose.

    Card item 8a: the small matrix is a smoke test and cannot satisfy LIVE TEST STATUS: COMPLETE.
    This makes that machine-checkable — the smoke subset must be a PROPER subset that misses
    invariants the full journey covers. If someone widens the smoke matrix until it covers
    everything, this fails and they must re-read 8a rather than silently reclassify the tier.
    """
    smoke = journey.covered_invariants(journey.SMOKE_SUBSET)
    whole = journey.covered_invariants([s.key for s in journey.JOURNEY])
    assert smoke < whole, (
        "the smoke subset now covers every invariant the journey does. Either the journey lost a "
        "step or the smoke matrix grew into the full tier — card item 8a says which is which")
    assert 7 not in smoke, "no smoke step invokes a tool, so it cannot prove stream ownership"
    assert 6 not in smoke, "no smoke step streams a long reply, so it cannot prove invariant 6"


def test_no_harness_runs_the_lifecycle_steps_and_the_gap_is_named():
    """Idle re-sweeps, reload/reseed and close/reopen are required by 8a and implemented nowhere.
    They are listed in UNIMPLEMENTED so the gap is a fact in the tree, not a memory. When one is
    implemented, delete its entry — this test then requires it to be in a harness subset."""
    for key in journey.UNIMPLEMENTED:
        s = journey.step(key)
        assert s.door == "lifecycle"
        assert key not in journey.RIG_SUBSET and key not in journey.SMOKE_SUBSET, (
            f"{key} is listed UNIMPLEMENTED but a harness now runs it — delete its entry")
    assert set(journey.UNIMPLEMENTED) <= {s.key for s in journey.JOURNEY}


def test_the_steps_that_invoke_a_tool_are_marked():
    """Card 8a's journey asks the CLI to create/modify/delete a real file. The FIRST half of
    checking that is knowing which steps invoke a tool — unchanged by the 2026-08-11 pivot,
    which changed WHERE they run (direct, like V1), not WHAT they are."""
    tool_steps = {s.key for s in journey.JOURNEY if s.needs_tool}
    assert tool_steps == {"snake_create", "snake_modify", "snake_delete"}
    for key in tool_steps:
        assert journey.step(key).door == "terminal"


#: THE 2026-08-11 OPERATOR CORRECTION, encoded as the contract that replaced the confinement
#: one. The words, because every test below is one of them executed against the tree:
#:
#:   V2 hosted crews must run like V1 as DIRECT PTY terminal processes in the assigned
#:   worktree, using normal HOME and credentials, with access to all task-authorized
#:   locations. Update 8a and live_matrix to exercise the actual production direct crew
#:   spawn path for all eight CLIs. Do not use confined_workspace, bwrap, disposable HOME,
#:   credential masks/copies, or bus proxies. Preserve the V2 history, tool-call,
#:   code-history, reload/reseed, rollover, and UI upgrades.
#:
#: The confinement contract that stood here (confined_workspace + assert_no_writes_outside +
#: write_within) is discarded WITH the mechanism it graded: a contract for a banned mechanism
#: is an invitation to rebuild it, which is exactly how the lane came back the last time.


def test_the_confinement_lane_is_gone_from_the_tree():
    """A discarded mechanism that stays importable is re-adopted by the next card — this
    run's own history is the proof, the raw bus bind and then a bridge both arriving as
    "just this once" fixes. The module, the bridge, and their test files are deleted."""
    for gone in ("chat_history/workspace.py",
                 "chat_history/secret_service_bridge.py",
                 "tests/test_confined_workspace.py",
                 "tests/test_secret_service_bridge.py"):
        assert not (_OBS / gone).exists(), (
            f"{gone} is back — the operator discarded the confinement lane 2026-08-11")
    import importlib
    with pytest.raises(ImportError):
        importlib.import_module("chat_history.workspace")


def test_the_journey_spawns_through_the_production_crew_path(live_matrix):
    """8a after the correction: the journey exercises the ACTUAL production autonomous CREW
    spawn path for all eight CLIs, and nothing from the banned list.

    WHICH SEAM, AND WHY IT IS NOT THE NEIGHBOURING ONE. The first attempt at this contract
    pinned ``actions.spawn_agent_pane`` — the UI "+" button's INTERACTIVE path, whose argv is
    ``config.AGENT_ARGV`` (still permission-prompting). A hosted crew role runs
    ``crew/service.py::_spawn_role -> actions.spawn_crew_agent``, whose argv is
    ``config.CREW_RUNTIMES`` (each CLI's auto-accept flag) under ``CREW_RUNTIME_POLICY``.
    actions.py documents the two as distinct, so a matrix driven through the interactive one
    is not evidence about crews — which is what the correction asked for."""
    src = (_OBS / "scripts" / "live_matrix.py").read_text(encoding="utf-8")
    for banned in ("confined_workspace", "sandbox_argv", "bwrap", "secret_service_bridge",
                   "credential_bridge", "_AGENT_SECRET_SERVICE", "_AGENT_RUNTIME_SOCKETS",
                   "chat_history.workspace", "chat_history import workspace"):
        assert banned not in src, (
            f"{banned!r} is back in the journey driver — discarded by operator correction "
            f"2026-08-11")
    assert re.search(r"spawn_crew_agent\(\s*runtime\s*=\s*cli\s*,\s*cwd\s*=", src), (
        "the journey must spawn each CLI through actions.spawn_crew_agent WITH a cwd — the "
        "production crew seam, not the UI's interactive spawn")
    assert "spawn_agent_pane(" not in src, (
        "the journey driver is back on the INTERACTIVE spawn seam (AGENT_ARGV); crews use "
        "spawn_crew_agent")


def test_the_journey_runs_every_hosted_runtime_unsandboxed_in_the_assigned_worktree(live_matrix):
    """The correction's other half, executed: all eight run through that seam, all eight are
    ``sandbox:False`` in the production policy, and the cwd is the ASSIGNED worktree — this
    checkout — rather than a scratch directory.

    A ``/tmp/journey-ws-*`` cwd (what the driver did before) boots each CLI in an empty folder:
    no repo, no project instructions, no state a crew role would see. Same seam, different
    measurement, and the row would not say which."""
    assert live_matrix.ASSIGNED_WORKTREE == _OBS.parent, (
        "the driver's assigned worktree is not this checkout — it is derived from the driver's "
        "own location on purpose, so a run cannot be pointed elsewhere by accident")
    assert (live_matrix.ASSIGNED_WORKTREE / ".git").exists(), (
        "the assigned worktree is not a git worktree — a crew role always runs in one")
    for cli in live_matrix.REQUIRED_CLIS:
        argv = config.CREW_RUNTIMES.get(cli)
        assert argv, f"{cli} is not a crew runtime — spawn_crew_agent would refuse it"
        assert cli not in config.CREW_RUNTIME_PLACEHOLDERS, f"{cli} is a placeholder runtime"
        policy = config.CREW_RUNTIME_POLICY.get(cli, {})
        assert policy.get("sandbox") is False, (
            f"CREW_RUNTIME_POLICY[{cli!r}] is not sandbox:False — the journey would measure a "
            f"jailed pane and call it direct")
        assert policy.get("cwd") == "worktree", (
            f"CREW_RUNTIME_POLICY[{cli!r}] does not run in a worktree")
        # The AUTONOMOUS argv is what the crew seam execs: crew_runtime_argv resolves argv[0]
        # for this OS and leaves the flags alone, and the flags are the autonomous part.
        assert config.crew_runtime_argv(cli)[1:] == list(argv[1:])
    # SEVEN auto-accept flags, named — a runtime that quietly lost its flag would stop being
    # autonomous and start blocking on a permission prompt mid-journey. opencode is the eighth
    # and has NO such flag (verified opencode 1.16.2, recorded at CREW_RUNTIMES): its
    # auto-accept lives in the operator's own ~/.config/opencode/opencode.json, which the direct
    # spawn inherits — the reason its crew argv equals its interactive one.
    for cli, flag in (("claude", "--dangerously-skip-permissions"),
                      ("codex", "--dangerously-bypass-approvals-and-sandbox"),
                      ("qwen", "--yolo"), ("kimi", "--auto"),
                      ("antigravity", "--dangerously-skip-permissions"),
                      ("hermes", "--yolo"), ("grok", "--always-approve")):
        assert flag in config.CREW_RUNTIMES[cli], f"{cli} lost its crew auto-accept flag"


def test_the_journey_records_the_spawn_it_actually_made(live_matrix):
    """The row must carry the seam, the resolved argv, the cwd and the sandbox decision, so a
    reader grades the spawn from the artefact instead of trusting the driver's docstring — the
    previous matrix claimed "the production direct path" in prose while calling the other
    function."""
    src = (_OBS / "scripts" / "live_matrix.py").read_text(encoding="utf-8")
    for key in ('"path"', '"resolved_argv"', '"cwd_is_assigned_worktree"', '"sandbox"',
                '"policy"', '"extra_args"', '"extra_args_reason"'):
        assert key in src, f"the spawn record does not carry {key}"
    assert "spawn_crew_agent (the production autonomous crew seam" in src
    # A pane-local flag is a DEVIATION from the bare production argv, so the default must be no
    # flags at all — otherwise a matrix could quietly measure a differently-configured CLI.
    assert live_matrix.EXTRA_ARGS == {} and live_matrix.EXTRA_ARGS_REASON == {}


def test_the_spawn_seam_itself_is_direct(live_matrix):
    """The seam the correction names, pinned at its definition: spawn_agent_pane builds the
    fixed allowlist argv, passes the generous _agent_env with HOME INHERITED (no HOME
    override anywhere in the spawn path), and posts straight to ptyd.

    The ban here is scoped to the DELETED lane (chat_history.workspace and its callers).
    The `local` wavefront runtime's bubblewrap arena in this same file is a DIFFERENT,
    still-legitimate mechanism — it jails local model soldiers, not the eight vendor CLIs
    the correction is about, and it predates the discarded lane."""
    src = (_OBS / "observatory" / "actions.py").read_text(encoding="utf-8")
    assert "def spawn_agent_pane" in src and "ptyd_client.spawn" in src, (
        "the production spawn seam moved — this contract grades observatory/actions.py")
    assert "_agent_env" in src, "the generous production env is gone from the spawn path"
    for banned in ("confined_workspace", "chat_history.workspace"):
        assert banned not in src, f"{banned!r} entered the production spawn path"


def test_the_crew_spawner_shares_the_direct_seam():
    """"V2 hosted crews must run like V1" — the crew spawner is the reference the journey
    was rewired to match, so its shape is pinned too: roles spawn through
    actions.spawn_crew_agent with the crew's own worktree cwd."""
    src = (_OBS / "crew" / "service.py").read_text(encoding="utf-8")
    assert re.search(r"spawn_crew_agent\([^)]*cwd", src), (
        "the crew spawner no longer passes the assigned worktree to the direct seam")
    for banned in ("confined_workspace", "chat_history.workspace"):
        assert banned not in src, f"{banned!r} entered the crew spawner"


def test_the_card_carries_the_non_waivable_journey_clause():
    """The clause is the reason this module exists; a doc edit that drops it must fail here.

    Phrase four and five are the 2026-08-11 operator correction, pinned the same way: the
    journey runs DIRECT, like V1, through the production spawn path. An edit that quietly
    restores the confinement requirement — or drops the correction — fails here."""
    card_path = _OBS / "docs" / "todo" / "CHAT_HISTORY_INGRESS_CHAIN_CURRENT_GOAL.md"
    if not card_path.is_file():
        pytest.skip("the train card is an internal record that the public tree does not ship")
    card = card_path.read_text(encoding="utf-8")
    for phrase in ("complete corpus journey",
                   "One canonical",
                   "direct PTY terminal processes",
                   "production direct crew spawn path",
                   "cannot satisfy"):
        pattern = r"\s+".join(re.escape(w) for w in phrase.split())
        assert re.search(pattern, card, re.I), (
            f"card item 8a no longer says {phrase!r} — the requirement this module implements "
            f"has been weakened or removed")

"""V2 isolation regression pin.

Fails if launch, config, teardown, desktop generation, or control-client defaults
resolve any classic V1 port, V1 identity filename, V1 systemd unit, or the V1
remote. Port/path identity only — no live process is started here.
"""

from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _load_sweep_recount():
    """The ONE recount helper lives in ``agent_observatory/tests/sweep_recount.py`` —
    a single source, loaded by file path so this suite adds no further ``sys.path``
    entries that could shadow packages (the pattern
    ``agent_observatory/tests/live_suite_target.py`` documents for
    ``suite_control/ports.py``)."""
    import importlib.util
    path = ROOT / "agent_observatory" / "tests" / "sweep_recount.py"
    spec = importlib.util.spec_from_file_location("_sweep_recount_for_v2_isolation", path)
    if spec is None or spec.loader is None:                 # pragma: no cover - packaging error
        raise RuntimeError(f"cannot load the recount helper from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

from suite_control.config import DEFAULTS, load_config
from suite_control.ports import (
    V1PortRefused,
    assert_no_v1_ports,
    v1_ports_in,
    DESKTOP_START,
    DESKTOP_STOP,
    OBS_LOGFILE,
    OBS_PIDFILE,
    OBSERVATORY_PORT,
    PTYD_LOGFILE,
    PTYD_PIDFILE,
    PTYD_PORT,
    SIDECAR_LOGFILE,
    SIDECAR_PIDFILE,
    SIDECAR_PORT,
    STANDALONE_PTYD_PORT,
    SYSTEMD_SIDECAR_UNIT,
    SYSTEMD_VTT_UNIT,
    V1_IDENTITY_NAMES,
    V1_PORTS,
    V2_IDENTITY_NAMES,
    V2_PORTS,
    VTT_LOGFILE,
    VTT_PIDFILE,
    VTT_PORT,
    WEB_PORT,
)
from suite_control.services import service_specs


def test_defaults_are_v2_port_namespace_not_v1():
    assert DEFAULTS["observatory_port"] == OBSERVATORY_PORT == 8131
    assert DEFAULTS["ptyd_port"] == PTYD_PORT == 8132
    assert DEFAULTS["vtt_port"] == VTT_PORT == 8177
    assert DEFAULTS["sidecar_port"] == SIDECAR_PORT == 8178
    for key in ("observatory_port", "ptyd_port", "vtt_port", "sidecar_port"):
        assert DEFAULTS[key] not in V1_PORTS, f"{key} must not default to a V1 port"
        assert DEFAULTS[key] in V2_PORTS


def test_load_config_without_env_never_falls_back_to_v1(tmp_path):
    # Empty env (only PATH) — no OBSERVATORY_PORT etc.
    cfg = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    assert cfg.observatory_port == 8131
    assert cfg.ptyd_port == 8132
    assert cfg.vtt_port == 8177
    assert cfg.sidecar_port == 8178
    env = cfg.service_environment()
    assert env["OBSERVATORY_PORT"] == "8131"
    assert env["PTYD_PORT"] == "8132"
    assert env["PTYD_BASE"] == "http://127.0.0.1:8132"
    assert env["VTT_PORT"] == "8177"
    assert env["STT_PORT"] == "8178"
    for port in (env["OBSERVATORY_PORT"], env["PTYD_PORT"], env["VTT_PORT"], env["STT_PORT"]):
        assert int(port) not in V1_PORTS


def test_service_specs_use_v2_ports_and_distinct_pid_log_names(tmp_path):
    cfg = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    specs = service_specs(cfg)
    assert specs["observatory"].port == 8131
    assert specs["ptyd"].port == 8132
    assert specs["vtt"].port == 8177
    assert specs["sidecar"].port == 8178
    names = {
        specs["observatory"].pidfile.name,
        specs["observatory"].logfile.name,
        specs["ptyd"].pidfile.name,
        specs["ptyd"].logfile.name,
        specs["vtt"].pidfile.name,
        specs["vtt"].logfile.name,
        specs["sidecar"].pidfile.name,
        specs["sidecar"].logfile.name,
    }
    assert names == {
        OBS_PIDFILE, OBS_LOGFILE,
        PTYD_PIDFILE, PTYD_LOGFILE,
        VTT_PIDFILE, VTT_LOGFILE,
        SIDECAR_PIDFILE, SIDECAR_LOGFILE,
    }
    assert names.isdisjoint(V1_IDENTITY_NAMES)
    assert names <= V2_IDENTITY_NAMES


def test_desktop_generation_uses_v2_names_not_v1(tmp_path):
    from suite_control.platform.linux.desktop import generate_desktop_files

    out = tmp_path / "desk"
    generated = generate_desktop_files(ROOT, out)
    basenames = {p.name for p in generated}
    assert basenames == {DESKTOP_START, DESKTOP_STOP}
    assert basenames.isdisjoint(V1_IDENTITY_NAMES)
    for path in generated:
        text = path.read_text(encoding="utf-8")
        assert "Agent-Observatory.desktop" not in path.name or "V2" in path.name
        assert "8031" not in text and "8032" not in text
        assert "8131" in text or "open" in text or "stop" in text


def test_systemd_unit_template_is_v2_named_and_ported():
    unit = (ROOT / "agent_observatory" / "voice" / "holo-stt-sidecar.service").read_text(
        encoding="utf-8"
    )
    assert "8178" in unit
    assert "8078" not in unit
    assert "/agent_observatory_v1/agent_observatory" not in unit
    assert "holo-stt-sidecar-v2" in unit
    assert SYSTEMD_SIDECAR_UNIT.split(".service")[0] in unit
    # The template must carry the placeholder, not a guessed path. `%h/agent_terminal_
    # suite_v2` resolved to $HOME/agent_observatory_clone, which does not exist on the
    # box this was written for — the checkout lives on a separate disk.
    assert "@SUITE_ROOT@" in unit
    directives = "\n".join(
        line for line in unit.splitlines() if not line.lstrip().startswith("#")
    )
    assert "%h/agent_observatory_v1" not in directives


def test_generated_systemd_unit_points_at_this_checkout(tmp_path):
    """The generated unit must name paths that EXIST, and never a V1 port."""
    from suite_control.platform.linux.desktop import generate_systemd_units

    generated = generate_systemd_units(ROOT, tmp_path / "units")
    assert [p.name for p in generated] == [SYSTEMD_SIDECAR_UNIT]
    body = generated[0].read_text(encoding="utf-8")
    assert "@SUITE_ROOT@" not in body
    assert str(ROOT) in body
    assert (ROOT / "agent_observatory" / "voice").is_dir(), \
        "the generated WorkingDirectory must be a real directory"
    for line in body.splitlines():
        if line.startswith(("WorkingDirectory=", "ExecStart=")):
            path = Path(line.split("=", 1)[1].split()[0])
            anchor = path if path.name != "python" else path.parents[2]
            assert str(anchor).startswith(str(ROOT)), f"unit escapes the checkout: {line}"
    assert not v1_ports_in(body), "a generated unit must never bake in a V1 port"


# systemd --user units are a Linux feature: the seam routes `repair --systemd-dir` to
# suite_control/platform/linux/desktop.py only on a Linux host (MAC-021: this test failed on
# macOS). The off-Linux contract is `test_repair_off_linux_writes_no_systemd_unit`.
@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="Linux-only: systemd --user unit generation (the off-Linux contract is "
                           "test_repair_off_linux_writes_no_systemd_unit)")
def test_repair_generates_the_systemd_unit(tmp_path):
    """The generator is REACHABLE from the CLI — a generator nothing calls is not a fix."""
    import argparse

    import suitectl

    parser = suitectl._parser()
    args = parser.parse_args(["repair", "--systemd-dir", str(tmp_path / "units"),
                              "--no-rebuild"])
    assert isinstance(args, argparse.Namespace)
    assert args.systemd_dir == tmp_path / "units"

    from suite_control import SuiteManager

    manager = SuiteManager(load_config(ROOT, environ={"PATH": os.environ.get("PATH", "")}))
    actions = manager.repair(systemd_dir=tmp_path / "units")
    assert any(SYSTEMD_SIDECAR_UNIT in action for action in actions), actions
    assert (tmp_path / "units" / SYSTEMD_SIDECAR_UNIT).is_file()


@pytest.mark.skipif(sys.platform.startswith("linux"),
                    reason="off-Linux contract; Linux generates the unit "
                           "(test_repair_generates_the_systemd_unit)")
def test_repair_off_linux_writes_no_systemd_unit(tmp_path):
    """The macOS/Windows half of the test above: the flag still parses (one CLI on every OS),
    but an OS without systemd gets a plain "no service units" line — no unit file, no
    directory, and no `systemctl` instruction it could not follow."""
    import suitectl

    args = suitectl._parser().parse_args(["repair", "--systemd-dir", str(tmp_path / "units"),
                                          "--no-rebuild"])
    assert args.systemd_dir == tmp_path / "units"

    from suite_control import SuiteManager

    # A throwaway root: the unsupported integration never reads the checkout, and `repair`
    # also tidies pidfiles — which must not be this checkout's live ones.
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    manager = SuiteManager(load_config(suite_root, environ={"PATH": os.environ.get("PATH", "")}),
                           output=lambda *_: None)
    actions = manager.repair(systemd_dir=tmp_path / "units")
    assert any(action.startswith("no service units for this OS") for action in actions), actions
    assert not any(SYSTEMD_SIDECAR_UNIT in action for action in actions), actions
    assert not any("systemctl" in action for action in actions), actions
    assert not (tmp_path / "units").exists()


@pytest.mark.parametrize("desktop", ["Agent-Observatory.desktop",
                                     "Agent-Observatory-Stop.desktop"])
@pytest.mark.parametrize("shape", ["plain", "uri", "no-field-code"])
def test_the_repo_root_launchers_resolve_the_checkout_however_the_manager_calls_them(
        desktop, shape):
    """The launcher's Exec resolver must locate this checkout in every call shape a desktop
    manager hands it over.

    Two defects have lived here. First, `Exec` was `root=$(dirname "$1")` on a bare `%k`,
    which resolves only for a PLAIN path %k — file:// URIs and an unexpanded %k both failed
    silently (Terminal=false). Then the GLib field-code pass itself bit: a literal `%` in
    the shell must be written `%%` inside Exec= or GLib strips `%/` as an unknown field code
    and dash aborts on the mangled expansion (09bcdda).

    This runs the resolver the way the shell will actually receive it: GLib's `%%` -> `%`
    unescaping applied to the raw Exec text, then /bin/sh (dash — the resolver is POSIX, no
    bashisms) in all three call shapes, with the final `exec` action replaced by a probe
    that prints the root it found. Requires it to locate this checkout's suitectl.py.
    """
    import shlex
    import subprocess

    path = ROOT / desktop
    exec_line = next(line[len("Exec="):] for line in
                     path.read_text(encoding="utf-8").splitlines()
                     if line.startswith("Exec="))
    argv = shlex.split(exec_line)
    assert argv[:2] == ["sh", "-c"], f"unexpected launcher shape: {exec_line}"
    # GLib expands %X field codes in Exec= before /bin/sh runs, and a literal % is written
    # %% — so the raw file text must be unescaped exactly once to model the shell's input.
    script = argv[2].replace("%%", "%")
    # Replace the final action (exec "$root/<launcher script>") with a probe that prints
    # what the resolver found.
    action = 'exec "$root/'
    assert action in script, f"launcher action shape changed, re-teach this probe: {exec_line}"
    script = script.split(action)[0] + 'printf %s "$root"'
    field = str(path)
    args = {"plain": [field, field],
            "uri": [f"file://{field}", f"file://{field}"],
            "no-field-code": [field]}[shape]
    out = subprocess.run(["/bin/sh", "-c", script, *args],
                         capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, f"{shape}: resolver failed: {out.stderr[:200]}"
    assert Path(out.stdout.strip()) == ROOT, (
        f"{shape}: launcher resolved {out.stdout.strip()!r}, not the checkout at {ROOT}")
    assert (Path(out.stdout.strip()) / "suitectl.py").is_file()


def test_teardown_scripts_default_to_v2_and_refuse_v1_ports():
    teardown = (ROOT / "pty_terminal" / "teardown.sh").read_text(encoding="utf-8")
    web_only = (ROOT / "pty_terminal" / "teardown_web_only.sh").read_text(encoding="utf-8")
    for src in (teardown, web_only):
        # Strip comments: the scripts may document why pkill is banned, but must never CALL it.
        code_lines = "\n".join(
            line for line in src.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
        assert not re.search(r"\bpkill\b", code_lines), "teardown must never call pkill"
        assert "REFUSED" in src
        assert "8031|8032|8021|8022|8077|8078" in src
    # Defaults must be V2 standalone, not V1.
    assert "WEB_PORT:-8121" in teardown
    assert "PTYD_PORT:-8122" in teardown
    assert "WEB_PORT:-8121" in web_only


def test_standalone_launchers_default_to_v2_ports():
    start_ptyd = (ROOT / "pty_terminal" / "start_ptyd.sh").read_text(encoding="utf-8")
    start_web = (ROOT / "pty_terminal" / "start_web.sh").read_text(encoding="utf-8")
    assert "8122" in start_ptyd
    assert "8022" not in start_ptyd
    assert "8121" in start_web and "8122" in start_web
    assert "8021" not in start_web
    assert STANDALONE_PTYD_PORT == 8122
    assert WEB_PORT == 8121


def test_control_client_defaults_resolve_to_v2_after_pane_scrub():
    """Panes scrub OBSERVATORY_PORT; crewctl/trainctl must still reach V2 8131."""
    crew = (ROOT / "agent_observatory" / "crew" / "cli.py").read_text(encoding="utf-8")
    train = (ROOT / "agent_observatory" / "train_cli.py").read_text(encoding="utf-8")
    obs_cfg = (ROOT / "agent_observatory" / "observatory" / "config.py").read_text(
        encoding="utf-8"
    )
    assert 'OBSERVATORY_PORT", "8131"' in crew or "OBSERVATORY_PORT', '8131'" in crew
    assert 'OBSERVATORY_PORT", "8131"' in train or "OBSERVATORY_PORT', '8131'" in train
    assert 'OBSERVATORY_PORT", "8131"' in obs_cfg
    assert 'http://127.0.0.1:8132' in obs_cfg
    # Must not ship a silent V1 default for the control plane.
    assert re.search(r'OBSERVATORY_PORT["\'],\s*["\']8031["\']', crew) is None
    assert re.search(r'OBSERVATORY_PORT["\'],\s*["\']8031["\']', train) is None
    assert re.search(r'OBSERVATORY_PORT["\'],\s*["\']8031["\']', obs_cfg) is None


def test_origin_remote_is_v2_repo_not_v1():
    """origin must be this repo — the private agent_observatory_clone, or the public
    agent_observatory built from it by scripts/build_public_tree.py — never the V1 remote."""
    import subprocess

    probe = subprocess.run(
        ["git", "remote", "get-url", "origin"], cwd=ROOT, text=True, capture_output=True
    )
    if probe.returncode != 0:
        # A fresh export (scripts/build_public_tree.py) or a tarball has no origin yet.
        pytest.skip("no origin remote configured")
    out = probe.stdout.strip()
    name = out.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    assert name in ("agent_observatory_clone", "agent_observatory"), out
    assert not out.rstrip("/").endswith("agent_observatory_v1.git")


def test_v1_ports_constant_lists_all_six():
    assert V1_PORTS == frozenset({8031, 8032, 8021, 8022, 8077, 8078})
    assert V2_PORTS == frozenset({8131, 8132, 8121, 8122, 8177, 8178})
    assert V1_PORTS.isdisjoint(V2_PORTS)
    assert SYSTEMD_VTT_UNIT == "vtt-transcript-v2.service"


def test_colour_render_defaults_to_v2_ptyd_not_v1():
    """BLOCKING: the colour render's `fetch_raw` / `render_pane` must never read V1 :8032 when env is bare."""
    src = (ROOT / "agent_observatory" / "observatory" / "colour_transcript.py").read_text(
        encoding="utf-8"
    )
    assert "8132" in src
    assert re.search(r'http://127\.0\.0\.1:8032', src) is None
    # The default string that `fetch_raw` / `render_pane` bind as their `base=` argument.
    assert 'PTYD_BASE", "http://127.0.0.1:8132"' in src or \
        "PTYD_BASE', 'http://127.0.0.1:8132'" in src
    assert "base: str = _PTYD" in src


def test_heads_tts_sidecar_defaults_to_v2_not_v1():
    heads_src = (ROOT / "agent_observatory" / "head_animator" / "heads.py").read_text(
        encoding="utf-8"
    )
    assert 'TTS_SIDECAR_URL", "http://127.0.0.1:8178"' in heads_src or \
        "TTS_SIDECAR_URL', 'http://127.0.0.1:8178'" in heads_src
    assert 'http://127.0.0.1:8078' not in heads_src


# ===========================================================================
# The TEST TREE itself. `test_v2_isolation.py` used to check launch/config/runtime
# only and never looked at the suites — so `agent_observatory/tests/
# test_mt_concurrent.py` sat at HEAD spawning four real agent CLIs on the LIVE V1
# suite, and three adapter modules defaulted `PTYD_BASE` to V1's :8032, every one of
# them passing this file.
#
# The guard is deliberately in two tiers, because a blanket "no 8031/8032 anywhere
# under tests/" would reject the tests that must name those ports to do their job —
# the jail containment proofs that assert V1 is UNREACHABLE, and the pane env-scrub
# tests whose fixture *is* a poisoned V1 environment.
#
#   Tier 1 (NOT waivable, applies to every file): a V1 port may never be the DEFAULT
#           of an environment lookup. That is the exact defect class found here, and
#           an allowlisted file must not be able to re-introduce it.
#   Tier 2 (allowlist-gated): a V1 port may not appear anywhere in executable code
#           unless the file is listed below with a reason. Docstrings and comments are
#           never executable and are always allowed.
# ===========================================================================

TEST_TREES = (
    "tests",
    "agent_observatory/tests",
    "agent_observatory/loop_engine/tests",
    "pty_terminal/tests",
)

# path (repo-relative) -> why this file is allowed to name a V1 port in executable code.
# Every entry is a test whose SUBJECT is V1: it proves V1 is denied, scrubbed, or never
# defaulted to. None of them dials V1.
V1_PORT_ALLOWLIST = {
    "tests/test_v2_isolation.py":
        "this file — the V1 port constants and the source patterns it forbids",
    "agent_observatory/tests/test_ha_s_c.py":
        "denylist proof: a jailed soldier's `curl :8031/:8032` must be REFUSED (V2's "
        ":8131/:8132 are asserted alongside)",
    "agent_observatory/tests/test_ha_s_f.py":
        "netns containment proof: :8031/:8032 must answer 000 from inside the jail",
    "agent_observatory/tests/test_ha_s_g.py":
        "incident-route containment proof: the jail must not reach :8031/:8032",
    "agent_observatory/tests/test_pane_env_scrub.py":
        "the fixture IS a poisoned V1 environment (PTYD_PORT=8032 …) that the pane spawn "
        "path must scrub",
    "pty_terminal/tests/test_pane_env_scrub.py":
        "same poisoned-V1-environment fixture, on ptyd's side of the seam",
    "agent_observatory/tests/test_p2b_sidecar.py":
        "asserts the sidecar origin never falls back to V1 :8031",
    "agent_observatory/tests/test_claude_transcript.py":
        "historical corpus fixture — a captured transcript line that happens to quote a "
        ":8077 URL; rewriting it would falsify the capture",
}

_DOC_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
_ENV_LOOKUPS = {"get", "setdefault"}


def _test_files():
    for tree in TEST_TREES:
        directory = ROOT / tree
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*.py")):
            yield path


def test_the_test_tree_sweep_walks_the_tree_it_claims():
    """The two V1-port tiers below walk every test tree — and for months nothing
    asserted the walk itself: a rglob over a wrong root yields zero files and both
    tiers report zero offences. The swept set must equal an independent recount
    (os.walk, pruned by bare dir NAME — root-relative by construction), failing in
    BOTH directions, and every named tree must still exist."""
    sr = _load_sweep_recount()
    missing = [t for t in TEST_TREES if not (ROOT / t).is_dir()]
    assert not missing, f"test trees that no longer exist — stale scope: {missing}"
    sr.assert_sweep_matches_recount(
        list(_test_files()),
        sr.recount_tree_files([ROOT / t for t in TEST_TREES], suffixes=(".py",)),
        what="the V1-port test-tree sweep")


def _docstring_constants(tree: ast.AST) -> set[int]:
    """Ids of the Constant nodes that are docstrings (never executable)."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, _DOC_OWNERS):
            continue
        body = getattr(node, "body", None)
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            found.add(id(body[0].value))
    return found


def _is_env_lookup(node: ast.Call) -> bool:
    """``os.environ.get(...)`` / ``environ.setdefault(...)`` and friends."""
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr not in _ENV_LOOKUPS:
        return False
    target = func.value
    if isinstance(target, ast.Name):
        return target.id in {"environ", "os"}
    if isinstance(target, ast.Attribute):
        return target.attr == "environ"
    return False


def test_no_test_file_defaults_an_environment_lookup_to_a_v1_port():
    """TIER 1 — not waivable, not allowlisted.

    ``os.environ.setdefault("PTYD_BASE", "http://127.0.0.1:8032")`` is how three adapter
    modules came to drive the live suite: absent an override they resolved V1 and then
    spawned real sessions there. A V1 port may never be the fallback of an env lookup in
    any test, including the files allowlisted below for other reasons.
    """
    offences = []
    for path in _test_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _is_env_lookup(node)):
                continue
            for default in node.args[1:]:
                if isinstance(default, ast.Constant) and v1_ports_in(default.value):
                    offences.append(
                        f"{path.relative_to(ROOT)}:{default.lineno} "
                        f"env lookup defaults to {default.value!r}"
                    )
    assert not offences, (
        "a test resolves a V1 port when its environment variable is absent — it will "
        "drive the LIVE protected suite:\n  " + "\n  ".join(offences)
    )


def test_v1_ports_in_test_code_are_confined_to_the_allowlist():
    """TIER 2 — allowlist-gated, with a reason required for every entry.

    Comments and docstrings are never executable and are always allowed, so historical
    notes keep their audit trail. What is gated is a V1 port reaching a *value* at
    runtime.
    """
    unexpected: list[str] = []
    for path in _test_files():
        relative = path.relative_to(ROOT).as_posix()
        if relative in V1_PORT_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = _docstring_constants(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or id(node) in docstrings:
                continue
            if not isinstance(node.value, (str, int)):
                continue
            ports = v1_ports_in(node.value)
            if ports:
                unexpected.append(
                    f"{relative}:{node.lineno} names V1 port(s) {sorted(ports)} "
                    f"in {node.value!r:.90}"
                )
    assert not unexpected, (
        "V1 ports appeared in executable test code outside the allowlist. If the file's "
        "SUBJECT is V1 (denial, scrub, or never-fall-back), add it to V1_PORT_ALLOWLIST "
        "with a reason; otherwise resolve the target from config:\n  "
        + "\n  ".join(unexpected)
    )


def test_the_v1_port_allowlist_has_no_stale_entries():
    """An allowlist entry that no longer names a V1 port is a hole waiting to be reused."""
    stale = []
    for relative, reason in V1_PORT_ALLOWLIST.items():
        path = ROOT / relative
        assert path.is_file(), f"allowlisted file does not exist: {relative}"
        assert reason.strip(), f"allowlist entry without a reason: {relative}"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = _docstring_constants(tree)
        if not any(
            isinstance(node, ast.Constant)
            and id(node) not in docstrings
            and isinstance(node.value, (str, int))
            and v1_ports_in(node.value)
            for node in ast.walk(tree)
        ):
            stale.append(relative)
    assert not stale, f"allowlist entries that no longer need one: {stale}"


#: How a test declares "I need a live suite". Every live-driving module in the tree uses one of
#: these, and a test that uses one MUST also carry the `live_suite` marker — otherwise it runs
#: in the default gate whenever a suite happens to be up, and writes into the real
#: <repo>/pane_logs through the live observatory.
#:
#: The rule is deliberately keyed on the DECLARATION, not on "does it look like it spawns".
#: Spawn calls appear all over the tree against in-process ASGI clients and stubs, which never
#: touch a daemon; matching those produced 20+ false positives. And a live test written with NO
#: guard at all cannot hide — it fails loudly the moment the suite is down.
_LIVE_DECLARATIONS = ("requires_ptyd", "_require_ptyd", "_require", "_up")


def test_every_test_declaring_a_live_suite_dependency_carries_the_marker():
    """N5: nothing was ENFORCING the lane, so it can rot back into the default gate.

    The lane is hand-applied — a marker beside each `skipif(not _up())` / `requires_ptyd` —
    which is the right place, because it keeps the lane and the runtime skip together. It is
    also exactly the shape that rots: add a guarded live test, forget the marker, and the
    documented gate starts writing into the live store again. That incident already happened
    once in this run, from the other direction.
    """
    tests_dir = ROOT / "agent_observatory" / "tests"
    offences = []
    for path in sorted(tests_dir.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module_marked = any(
            "live_suite" in ast.dump(node)
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(getattr(target, "id", "") == "pytestmark" for target in node.targets)
        )
        if module_marked:
            continue
        marked_helpers = {
            getattr(node, "name", None) or getattr(node.targets[0], "id", None)
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.Assign)) and "live_suite" in ast.dump(node)
        }
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
                continue
            calls = {n.func.id for n in ast.walk(node)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            decorators = {getattr(d, "id", getattr(getattr(d, "func", None), "id", ""))
                          for d in node.decorator_list}
            declares = bool(calls & set(_LIVE_DECLARATIONS)) or bool(
                decorators & set(_LIVE_DECLARATIONS))
            if not declares:
                continue
            if "live_suite" in ast.dump(node) or decorators & marked_helpers:
                continue
            offences.append(f"{path.name}::{node.name}")
    assert not offences, (
        "these tests declare a live-suite dependency but carry no `live_suite` marker, so they "
        "run in the default gate whenever a suite is up and write into the live pane_logs "
        "store:\n  " + "\n  ".join(offences)
        + "\nAdd pytest.mark.live_suite beside the existing skipif/requires_ptyd declaration."
    )


def test_the_live_marker_sweep_walks_the_test_tree_it_claims():
    """The glob above could come back empty (a renamed tests dir) and report zero
    offences over zero modules. The swept set must equal an independent recount
    (os.walk — root-relative by construction), failing in BOTH directions."""
    sr = _load_sweep_recount()
    tests_dir = ROOT / "agent_observatory" / "tests"
    assert tests_dir.is_dir(), f"tests dir missing — the marker sweep is vacuous: {tests_dir}"
    sr.assert_sweep_matches_recount(
        sorted(tests_dir.glob("test_*.py")),
        {p for p in sr.recount_tree_files([tests_dir], suffixes=(".py",), recursive=False)
         if p.name.startswith("test_")},
        what="the live_suite marker sweep")


def test_live_driving_tests_resolve_their_target_from_config():
    """The four modules that spawn real sessions must use the shared V2 resolver.

    Named individually rather than pattern-matched: these are the ones that type into a
    real PTY, and a future one added without the resolver should have to be listed here
    deliberately.
    """
    helper = ROOT / "agent_observatory" / "tests" / "live_suite_target.py"
    assert helper.is_file(), "the shared V2 target resolver is missing"
    for name in ("test_mt_concurrent.py", "test_ptyd_client.py",
                 "test_d_read_adapter.py", "test_e_write_adapter.py"):
        src = (ROOT / "agent_observatory" / "tests" / name).read_text(encoding="utf-8")
        assert "from live_suite_target import" in src, \
            f"{name} does not resolve its target through live_suite_target"


# ===========================================================================
# Operator DOCS. Before 2026-08-04 not one document in this repo mentioned 8131/8132, and
# the ones an operator actually follows to run the suite all taught V1's ports — so the
# documented way to use V2 was to drive V1. Historical and archived material is NOT
# covered here on purpose: it is evidence, it is preserved as written, and it carries a
# dated header instead.
# ===========================================================================

CURRENT_OPERATOR_DOCS = (
    "README.md",
    "agent_observatory/README.md",
    "pty_terminal/README.md",
    "agent_observatory/docs/INDEX.md",
    "agent_observatory/docs/architecture/architecture.md",
    "agent_observatory/docs/architecture/backend.md",
    "agent_observatory/docs/architecture/voice.md",
    "agent_observatory/docs/architecture/crew.md",
    "agent_observatory/docs/architecture/ADD_A_NEW_AGENT.md",
    "agent_observatory/docs/LINUX_OBSERVATORY_TEST_GUIDE.md",
    "docs/install-windows-wsl.md",
    # The README's sections moved to their own pages on 2026-11-20; the ones an
    # operator follows to run the suite stay covered. (platform-support.md and
    # layout.md name no port at all, as their README sections never did.)
    "docs/install-linux.md",
    "docs/install-macos.md",
    "docs/after-install.md",
    "docs/configuration.md",
    "docs/testing.md",
    "docs/features.md",
    "SECURITY.md",
    "skills/crew-deck/SKILL.md",
    "skills/crew-train/SKILL.md",
    "video_transformation_to_text/README.md",
)

# Lines in a CURRENT doc that legitimately name a V1 port because their SUBJECT is V1 or a
# preserved historical quote. Matched as substrings; each needs a reason.
#
# The general rule is stricter than a per-line allowlist and needs no maintenance: a line
# that names a V1 port must SAY "V1" on that same line. Prose that has to mention :8031
# therefore labels it every time, and a stray renumbering miss cannot hide behind a
# paragraph that mentioned V1 three lines earlier.
CURRENT_DOC_V1_EXCEPTIONS = {
    "Ops report (2026-07-21, archived)":
        "an archived measurement OF V1 — renumbering it would falsify the finding",
}


def test_current_operator_docs_teach_v2_ports():
    offences = []
    for relative in CURRENT_OPERATOR_DOCS:
        path = ROOT / relative
        assert path.is_file(), f"listed operator doc is missing: {relative}"
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not v1_ports_in(line):
                continue
            if any(marker in line for marker in CURRENT_DOC_V1_EXCEPTIONS):
                continue
            if re.search(r"\bV1\b", line):
                continue        # prose about V1 must label it on the same line
            offences.append(f"{relative}:{number}: {line.strip()[:120]}")
    assert not offences, (
        "a current operator doc teaches a V1 port — following it drives the live protected "
        "suite:\n  " + "\n  ".join(offences)
    )


def test_current_operator_docs_actually_name_the_v2_ports():
    """The inverse of the check above: renumbering must not have simply deleted the ports."""
    missing = [
        relative for relative in CURRENT_OPERATOR_DOCS
        if not any(str(port) in (ROOT / relative).read_text(encoding="utf-8")
                   for port in sorted(V2_PORTS))
    ]
    assert not missing, f"operator docs that name no V2 port at all: {missing}"


# The historical-doc sweep audits the PROJECT's documents, so what counts as "not the
# project" is asked of git rather than listed here by hand. A hand-written skip list is
# only ever as complete as the last incident: this one began as three names
# (`.train-worktrees/`, `space_hub/`, `pane_logs/`) and git reports 68 ignored directories,
# every `.venv/` among them — so the sweep was reading vendored package docs, and any of
# the other 65 could re-trip it the moment one acquired a `.md` naming a V1 port.
#
# `pane_logs/` is the reason this must be a rule and not a list: it is the LIVE transcript
# store, so an agent that merely QUOTES an unlabelled V1 port writes those words to disk and
# fails the guard with them (measured 2026-08-19 — the sweep flagged this session's own chat
# transcript). A guard that reads files git excludes fails forever, and new ignored trees
# appear with every train run.
#
# Returned as root-relative POSIX directory paths, NOT bare names: a name-prune would also
# skip a TRACKED directory that happens to share a name with an ignored one, and silently
# not auditing a real document is the one failure this guard must never have.
def _git_ignored_dirs():
    """Directories git itself excludes, straight from git — the policy, not a copy of it."""
    import subprocess

    out = subprocess.run(
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
        cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return frozenset(entry.rstrip("/") for entry in out.split("\0") if entry.endswith("/"))


def _under_ignored_dir(relative: Path, ignored: frozenset) -> bool:
    """True when any ANCESTOR of ``relative`` is an ignored directory."""
    parts = relative.parts
    return any("/".join(parts[:i]) in ignored for i in range(1, len(parts)))


def _historical_doc_sweep_files():
    """The markdown the dated-header sweep walks — the ONE list, so its companion recount
    grades what the sweep actually read rather than a private reconstruction of it."""
    ignored = _git_ignored_dirs()
    return sorted(path for path in ROOT.rglob("*.md")
                  if not _under_ignored_dir(path.relative_to(ROOT), ignored))


def test_historical_docs_that_name_v1_ports_carry_a_dated_header():
    """Historical docs keep their body; they gain a header so nobody follows them by mistake.

    Scoped to documents in LIVE locations. ``docs/archive/`` and ``docs/research/`` are
    preserved untouched and covered by one pointer in ``docs/archive/README.md``.
    """
    # The private header, or the shorter note the public export puts in its place.
    header_markers = ("HISTORICAL — the `80xx` ports below are V1's",
                      "written for an earlier port layout")
    skip_dirs = ("docs/archive/", "docs/research/", "harness_research/",
                 "head_animator/versions/")
    current = set(CURRENT_OPERATOR_DOCS)
    missing = []
    for path in _historical_doc_sweep_files():
        relative = path.relative_to(ROOT).as_posix()
        if relative in current or any(skip in relative for skip in skip_dirs):
            continue
        if relative.startswith("agent_observatory/docs/todo/CHAT_HISTORY") or \
                relative.startswith("agent_observatory/docs/todo/V2_MIGRATION"):
            continue    # the live contract + state docs, maintained not archived
        text = path.read_text(encoding="utf-8")
        if not v1_ports_in(text) or any(marker in text for marker in header_markers):
            continue
        # The SAME escape the current-doc guard applies, so one rule covers both sweeps:
        # prose about V1 must label it on the same line. A doc whose every V1-port line
        # already says V1 cannot be followed by mistake, so a dated header would add
        # nothing — and stamping one on a LIVE card (a `Status: ready` fix card whose line
        # is a do-not-touch warning) would make the document lie to quiet a test.
        if all(re.search(r"\bV1\b", line)
               or any(marker in line for marker in CURRENT_DOC_V1_EXCEPTIONS)
               for line in text.splitlines() if v1_ports_in(line)):
            continue
        missing.append(relative)
    assert not missing, (
        "historical docs in live locations name V1 ports with no dated header — an operator "
        "following one would drive the protected suite:\n  " + "\n  ".join(missing)
    )


def test_the_historical_doc_sweep_walks_the_tree_it_claims():
    """The sweep above walks the checkout under ONE skip policy and no guard: a wrong
    ROOT yields zero markdown and zero missing headers, and a skip rule that quietly
    stopped skipping is just as invisible. The swept set must equal an independent
    recount (os.walk — root-relative by construction) carrying that SAME policy as
    data, failing in BOTH directions."""
    sr = _load_sweep_recount()
    sr.assert_sweep_matches_recount(
        _historical_doc_sweep_files(),
        sr.recount_tree_files([ROOT], suffixes=(".md",),
                              prune_rel_dirs=_git_ignored_dirs()),
        what="the historical-docs dated-header sweep")


def test_the_archive_carries_one_pointer_instead_of_57_rewrites():
    readme_path = ROOT / "agent_observatory" / "docs" / "archive" / "README.md"
    if not readme_path.is_file():
        pytest.skip("docs/archive is an internal record that the public tree does not ship")
    readme = readme_path.read_text(encoding="utf-8")
    assert "Ports in this folder are V1's" in readme
    assert "8131" in readme and "8132" in readme


# ===========================================================================
# The fail-closed rule: a RESOLVED V1 port refuses to run, and says where it came from.
# Precedence itself is untouched — reversing it globally would break every legitimate
# `PTYD_PORT=… suitectl start`.
# ===========================================================================

def test_inherited_ptyd_port_is_refused_not_silently_obeyed(tmp_path):
    """PTYD_PORT=8032 in the environment beats suite.local.toml. That is correct
    precedence and a live hazard: V1's own launcher exports it into every pane, so a V2
    daemon started from a pane bound and read the operator's real sessions."""
    (tmp_path / "suite.local.toml").write_text("[ports]\nptyd=8132\n", encoding="utf-8")
    with pytest.raises(V1PortRefused) as excinfo:
        load_config(tmp_path, environ={"PATH": os.environ.get("PATH", ""),
                                       "PTYD_PORT": "8032"})
    message = str(excinfo.value)
    assert "ptyd_port" in message and "8032" in message
    assert "PTYD_PORT" in message, "the refusal must name the variable that caused it"


@pytest.mark.parametrize(
    "variable,value",
    [("OBSERVATORY_PORT", "8031"), ("PTYD_PORT", "8032"),
     ("VTT_PORT", "8077"), ("STT_PORT", "8078")],
)
def test_every_v1_service_port_is_refused_from_the_environment(tmp_path, variable, value):
    with pytest.raises(V1PortRefused):
        load_config(tmp_path, environ={"PATH": os.environ.get("PATH", ""), variable: value})


def test_a_v1_port_on_the_command_line_is_refused_too(tmp_path):
    """`--ptyd-port 8032` is explicit, and still wrong: V1 is not ours to bind."""
    with pytest.raises(V1PortRefused) as excinfo:
        load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")},
                    overrides={"ptyd_port": 8032})
    assert "command line" in str(excinfo.value)


def test_inherited_ptyd_ws_base_cannot_survive_into_the_service_environment(tmp_path):
    """PTYD_WS_BASE is owned by no config field, and observatory/config.py only derives it
    when the variable is ABSENT. An inherited ws://127.0.0.1:8032 therefore reached the
    services untouched: HTTP on V2, every pane websocket on live V1."""
    config = load_config(tmp_path, environ={
        "PATH": os.environ.get("PATH", ""),
        "PTYD_WS_BASE": "ws://127.0.0.1:8032",
    })
    env = config.service_environment()
    assert env["PTYD_WS_BASE"] == "ws://127.0.0.1:8132"
    assert env["PTYD_BASE"] == "http://127.0.0.1:8132"


def test_the_refusal_can_be_asked_for_deliberately(tmp_path):
    """`allow_v1_ports=True` exists so THIS file can build the offending config; nothing
    in the runtime passes it."""
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", ""),
                                            "PTYD_PORT": "8032"},
                         allow_v1_ports=True)
    assert config.ptyd_port == 8032
    runtime_callers = (ROOT / "suitectl.py").read_text(encoding="utf-8")
    assert "allow_v1_ports" not in runtime_callers


def test_v1_port_detection_does_not_fire_on_lookalikes():
    """18031 and 80311 are not 8031; a false positive here would block a real config."""
    assert v1_ports_in(18031) == set()
    assert v1_ports_in("OBSERVATORY_PORT=18031") == set()
    assert v1_ports_in("http://127.0.0.1:80311/") == set()
    assert v1_ports_in("http://127.0.0.1:8031/") == {8031}
    assert v1_ports_in(8032) == {8032}
    assert v1_ports_in(None) == set() and v1_ports_in(True) == set()


def test_assert_no_v1_ports_reports_every_offender_with_its_source():
    with pytest.raises(V1PortRefused) as excinfo:
        assert_no_v1_ports([
            ("ptyd_port", 8032, "inherited environment variable PTYD_PORT"),
            ("observatory_port", 8031, "suite.local.toml"),
            ("vtt_port", 8177, "built-in default"),
        ])
    message = str(excinfo.value)
    assert "PTYD_PORT" in message and "suite.local.toml" in message
    offences = [line for line in message.splitlines() if "->" in line]
    assert len(offences) == 2, offences
    assert not any("vtt_port" in line for line in offences), \
        "a V2 port must not be reported as an offence"


def test_wavefront_shell_denylist_covers_v2_ports():
    shell_src = (ROOT / "holo_army" / "wavefront" / "tools" / "shell.py").read_text(
        encoding="utf-8"
    )
    assert r":813[12]" in shell_src or ":8131" in shell_src
    inv = (ROOT / "agent_observatory" / "crew" / "invariant.sh").read_text(encoding="utf-8")
    for p in ("8131", "8132", "8031", "8032"):
        assert p in inv


#: Operator-facing script trees. NOT tests, NOT launchers, NOT service specs — the three scopes
#: the guards above already walk. `agent_observatory/scripts/` was in none of them.
SCRIPT_TREES = (
    "agent_observatory/scripts",
    "scripts",
)


def _script_files():
    for tree in SCRIPT_TREES:
        directory = ROOT / tree
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*.py")):
            yield path


def test_no_operator_script_DEFAULTS_to_a_v1_port():
    """TIER 1, and the scope this family did not have.

    `vendor_control_diff.py` shipped `ap.add_argument("--ptyd-base",
    default="http://127.0.0.1:8032")` — V1's PROTECTED ptyd as the no-flag default, in a script
    living in the V2 tree. It was the OUTLIER among its own siblings: `live_matrix.py` takes
    `config.PTYD_BASE` and `classify_pane_colour.py` takes `os.environ.get("PTYD_BASE", <V2>)`.
    One directory, three scripts, and only the one that hardcoded a default landed on production.

    WHY THE EXISTING GUARDS MISSED IT, which is the part worth keeping. This module already walks
    config defaults, service specs, systemd templates, teardown scripts, standalone launchers,
    every TEST tree and the docs. Each of those scopes was added by the audit that found a defect
    there. `agent_observatory/scripts/` had never had one, so it was never walked — a scope fitted
    to the last defect is not a scope, and this is that lesson arriving in the isolation suite
    itself.

    EXECUTABLE ONLY: docstrings are excluded, because a script may legitimately QUOTE a V1 port to
    say what it must never dial — the usage block right above the offending line did exactly that
    and is fine once it names V2.

    A HOST-QUALIFIED TARGET, not any four-digit number. `v1_ports_in` matches a bare `:8078`
    anywhere in a string, which is right for resolving a runtime value and wrong for sweeping
    literals: it flags `verify_talk_voicegate.py`, where the only hit is `:8078` inside a COMMENT
    in an embedded browser stub that dials nothing. That is a guard crying wolf, which is how a
    real hit gets waved through — this card's own sentence. So the shape has to be something that
    could actually be dialled: a host or a scheme in front of the port.
    """
    dialable = re.compile(r"(?:https?://|wss?://|127\.0\.0\.1:|localhost:|0\.0\.0\.0:)")
    offences = []
    for path in _script_files():
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
        except (OSError, SyntaxError):                                   # pragma: no cover
            continue
        docstrings = _docstring_constants(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or id(node) in docstrings:
                continue
            value = node.value
            if isinstance(value, bool):
                continue
            if isinstance(value, int) and v1_ports_in(value):
                offences.append(f"{path.relative_to(ROOT)}:{node.lineno} "
                                f"executable port literal {value!r}")
            elif isinstance(value, str) and v1_ports_in(value) and dialable.search(value):
                offences.append(f"{path.relative_to(ROOT)}:{node.lineno} "
                                f"executable literal {value[:120]!r}")
    assert not offences, (
        "a script in the V2 tree carries a V1 port in EXECUTABLE code — with no flag passed it "
        "dials the protected instance this card's first rule says never to drive:\n  "
        + "\n  ".join(offences))


def test_that_script_scope_actually_walks_the_scripts_it_claims():
    """A scope that resolves to nothing passes forever, silently.

    The sibling `test_the_doc_scope_actually_contains_the_docstrings_it_claims_to_watch` exists
    for the same reason: this module's own history is guards whose reach was narrower than their
    name. Asserted against the file the defect was IN, so a rename or a move fails here rather
    than quietly emptying the sweep. The count floor is DERIVED — equality with an
    independent recount of the same scope, failing in BOTH directions; the typed
    `> 10` this replaced could only rot as the tree grew.
    """
    walked = {p.relative_to(ROOT).as_posix() for p in _script_files()}
    assert walked, f"the script scope resolved to nothing — {SCRIPT_TREES} is wrong"
    assert "agent_observatory/scripts/vendor_control_diff.py" in walked, (
        "the sweep no longer reaches the script this guard was written for")
    sr = _load_sweep_recount()
    missing = [t for t in SCRIPT_TREES if not (ROOT / t).is_dir()]
    assert not missing, f"script trees that no longer exist — stale scope: {missing}"
    sr.assert_sweep_matches_recount(
        list(_script_files()),
        sr.recount_tree_files([ROOT / t for t in SCRIPT_TREES], suffixes=(".py",)),
        what="the operator-script scope")


# ===========================================================================
# The runtime-path seam: a service must write the pidfile/logfile CONFIG names it.
#
# ``test_service_specs_use_v2_ports_and_distinct_pid_log_names`` above already pins the NAMES,
# and it earns its keep — a wholesale file copy out of the V1 checkout on 2026-08-13 deleted
# `_runtime_path` and hardcoded V1's `obs_suite.pid`/`vtt_suite.pid`/`sidecar_suite.pid` over
# V2's `*.pid`, and that test fails on exactly that. It went unnoticed for six days anyway,
# which is worth stating plainly: the pin was there, the suite simply was not run. A guard only
# guards while someone runs it.
#
# What the names pin CANNOT see is a spec that hardcodes the RIGHT names. `root / "obs.pid"`
# passes it while the config seam underneath is gone — and with the seam goes every
# `SUITE_*_PIDFILE` override and any deployment that puts runtime files somewhere else, both
# failing in silence because the service still starts. These pin the seam rather than the
# spelling: whatever config declares is what the spec must resolve to, including under an
# operator override and an absolute path.
# ===========================================================================

#: service name -> the config key prefix it reads (``observatory`` reads ``obs_*``).
_RUNTIME_PATH_SERVICES = {"ptyd": "ptyd", "observatory": "obs", "vtt": "vtt", "sidecar": "sidecar"}


def _clean_env():
    return {"PATH": os.environ.get("PATH", "")}


def test_every_service_resolves_its_pidfile_and_logfile_from_config(tmp_path):
    """Not one hardcoded name among them — each spec equals what config declares."""
    config = load_config(tmp_path, environ=_clean_env())
    specs = service_specs(config)
    for service, prefix in _RUNTIME_PATH_SERVICES.items():
        spec = specs[service]
        for kind in ("pidfile", "logfile"):
            declared = getattr(config, f"{prefix}_{kind}")
            assert getattr(spec, kind) == tmp_path / declared, (
                f"{service}.{kind} does not resolve to the configured {prefix}_{kind} "
                f"({declared!r}) — a hardcoded path has been substituted for the config seam")


def test_the_runtime_paths_carry_the_V2_identity_not_V1s(tmp_path):
    """The half of 200910c that the 2026-08-13 copy undid: these are `*_v2`, never `*_suite`."""
    specs = service_specs(load_config(tmp_path, environ=_clean_env()))
    for service in _RUNTIME_PATH_SERVICES:
        for kind in ("pidfile", "logfile"):
            name = getattr(specs[service], kind).name
            assert name in V2_IDENTITY_NAMES, f"{service}.{kind} lost the V2 identity: {name}"
            assert "_suite." not in name, (
                f"{service}.{kind} is V1's name ({name}) — this is the exact regression a "
                f"wholesale file copy out of the V1 checkout reintroduces")


@pytest.mark.parametrize("service,prefix", sorted(_RUNTIME_PATH_SERVICES.items()))
def test_an_operator_override_reaches_the_spec(tmp_path, service, prefix):
    """`SUITE_*_PIDFILE` is a documented override; a hardcoded spec ignores it in silence."""
    config = load_config(tmp_path, environ={**_clean_env(),
                                            f"SUITE_{prefix.upper()}_PIDFILE": "chosen.pid"})
    assert service_specs(config)[service].pidfile == tmp_path / "chosen.pid"


def test_an_absolute_runtime_path_is_taken_as_given(tmp_path):
    """Relative values hang off the suite root; an absolute one is already an answer."""
    elsewhere = tmp_path / "runtime" / "obs.pid"
    config = load_config(tmp_path, environ={**_clean_env(),
                                            "SUITE_OBS_PIDFILE": str(elsewhere)})
    assert service_specs(config)["observatory"].pidfile == elsewhere


def test_the_install_guide_clones_and_enters_the_V2_repo():
    """install.sh's bootstrap was fixed to clone V2, but README step 3 kept cloning V1 — a fresh
    machine following the GitHub guide installed the OTHER suite. Guard every entry point: the
    install steps now live in their own pages, linked from the README."""
    v1_repo = re.compile(r"AccipiterTechGuy/agent_observatory_v1(?!_v2)")
    v1_dir = re.compile(r"\bcd agent_observatory_v1(?!_v2)\b")
    for doc in ("README.md", "install.sh", "docs/install-linux.md", "docs/install-macos.md"):
        for number, line in enumerate((ROOT / doc).read_text(encoding="utf-8").splitlines(), 1):
            assert not v1_repo.search(line), f"{doc}:{number} names the V1 repo: {line.strip()}"
            assert not v1_dir.search(line), f"{doc}:{number} enters a V1 checkout: {line.strip()}"

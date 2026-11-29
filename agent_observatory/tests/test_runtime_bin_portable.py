"""PORTABLE BINARY RESOLUTION — one seam (``config.resolve_agent_bin``) for every spawn + probe.

WHY THIS EXISTS. ``CREW_RUNTIMES`` declares a runtime as a COMMAND plus its autonomous flags, and
the code used to hand that bare command straight to ``ptyd`` / ``subprocess``. That is a Linux-only
assumption wearing plain clothes: the npm-shipped CLIs (codex, opencode, qwen, agy) install on
Windows as ``.cmd`` shims, and ``CreateProcess("codex")`` only ever tries ``codex.exe`` — it never
consults PATHEXT — so the bare name raises ``FileNotFoundError`` before the CLI is reached. The
runtimes that DID resolve everywhere did it by hardcoding ``~/.local/bin/<cli>``, which is the same
bug from the other end (a POSIX install convention, baked in).

``shutil.which`` is the portable answer to both — it consults PATHEXT on Windows and returns an
ABSOLUTE path on Mac/Linux (so a spawned pane never depends on its own PATH, which is the property
the hardcoded paths were reaching for). These tests drive the resolver by OVERRIDING PATH and the
env, because that is the only way to prove the resolution ORDER rather than restate it.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
from pathlib import Path

import pytest

from observatory import config

#: The runtimes the goal names — every one of them a bare command that must resolve via PATH.
_BARE_COMMAND_RUNTIMES = ["claude", "codex", "opencode", "qwen", "antigravity", "grok"]


def _win_cmd_ext() -> str:
    """``.cmd`` spelled exactly as %PATHEXT% spells it: ``shutil.which`` returns the name with
    PATHEXT's case (``codex.CMD``), so a fake written as ``codex.cmd`` would resolve to a path
    that differs from it in case only."""
    for ext in (os.environ.get("PATHEXT") or ".CMD").split(os.pathsep):
        if ext.lower() == ".cmd":
            return ext
    return ".CMD"


def _fake_cli(dirpath: Path, name: str) -> Path:
    """An executable file named ``name`` in ``dirpath`` — a stand-in for an installed CLI.

    On Windows it is ``name.cmd``, the shape npm installs there: ``CreateProcess`` and
    ``shutil.which`` find a command only by a PATHEXT extension, never by its bare name."""
    dirpath.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        p = dirpath / (name + _win_cmd_ext())
        p.write_text("@exit /b 0\r\n", encoding="utf-8")
        return p
    p = dirpath / name
    p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return p


@pytest.fixture()
def only_path(tmp_path, monkeypatch):
    """PATH contains EXACTLY one dir (tmp) — so a resolution can only come from what we put there.

    It is NOT enough to override PATH: step 1 of ``resolve_agent_bin`` is an env override
    (``<NAME>_BIN`` / ``OBSERVATORY_<NAME>_BIN``) that BEATS PATH, so a real install exposed through
    the env defeats this isolation. ``.suite.local.env`` exports ``KIMI_BIN=~/.kimi-code/bin/kimi``,
    and this fixture used to hand-list only codex/grok/qwen — so once kimi joined the parametrize
    lists its override leaked and ``[kimi]`` resolved to the real binary instead of the fake tmp one.
    Derive the vars to clear from the SAME lists the tests drive, so a newly-covered agent can never
    silently re-open the hole again.

    The env is not the only thing that leaks in. Since 4a8712f the OPERATOR may override a spawn
    command per CLI (Settings -> Agent spawn commands), and ``spawn_argv`` returns that override
    INSTEAD of the code table — so a machine whose operator has set, say,
    ``claude --dangerously-skip-permissions`` made every "the declared flags survive the resolver"
    assertion below compare a live YAML against the code default and fail. These tests are about the
    RESOLVER, so the override is neutralised here the same way the ``<CLI>_BIN`` vars are; the
    override lane has its own test (``test_an_operator_override_replaces_the_declared_flags``).

    HOME is redirected into tmp for the same reason, one step later in the order: step 4 searches
    ``known_bin_dirs()``, which is mostly derived from HOME (``~/.nvm/versions/node/*/bin``,
    ``~/.local/bin``, …). On a REAL developer machine those dirs hold real CLIs, so without this
    the resolver would answer from the machine instead of from what a test put in tmp — the same
    leak the ``<CLI>_BIN`` clearing below already had to close once for step 1.

    HOME cannot isolate the two MACHINE-WIDE entries (``/usr/local/bin``, ``/opt/homebrew/bin``),
    which on a developer's Mac routinely hold a real codex. Those are dropped here rather than
    faked: this file tests the resolution ORDER, and a step-4 hit from outside tmp proves nothing
    about order while breaking "found nothing" on exactly the machines we most want green.
    """
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", str(d))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(config, "_POSIX_BIN_DIRS",
                        tuple(p for p in config._POSIX_BIN_DIRS if p.startswith("~")))
    for var in ("NVM_DIR", "NVM_HOME", "FNM_DIR", "VOLTA_HOME", "PNPM_HOME", "BUN_INSTALL",
                "OPENCODE_INSTALL_DIR", "XDG_BIN_DIR", "npm_config_prefix", "NPM_CONFIG_PREFIX",
                "OBSERVATORY_AGENT_BIN_DIRS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(config, "_spawn_command_override", lambda kind, name: [])
    for name in set(_BARE_COMMAND_RUNTIMES) | set(_UI_AGENTS):
        key = re.sub(r"[^A-Za-z0-9]", "_", name).upper()   # same normalisation _bin_env_override uses
        monkeypatch.delenv(f"{key}_BIN", raising=False)
        monkeypatch.delenv(f"OBSERVATORY_{key}_BIN", raising=False)
    for var in ("GROK_HOME", "GROK_MODELS_CACHE_FILE"):     # non-BIN grok knobs, unrelated to PATH
        monkeypatch.delenv(var, raising=False)
    return d


# ============================================================ the resolution ORDER
def test_bare_command_resolves_through_PATH_not_a_bare_name(only_path):
    """A bare `codex` becomes the ABSOLUTE binary PATH holds — this is the Windows fix.

    On Windows the same call returns `codex.cmd` (shutil.which reads PATHEXT); on POSIX it returns
    the absolute path, which is what makes the spawned pane independent of its OWN env.
    """
    installed = _fake_cli(only_path, "codex")
    assert config.resolve_agent_bin("codex", runtime="codex") == str(installed)


def test_windows_cmd_shim_is_whatever_shutil_which_says(monkeypatch):
    """The resolver DELEGATES to `shutil.which` — that delegation IS the PATHEXT support.

    PATHEXT is an OS behaviour we cannot fake on Linux, so what is provable here is the seam: a
    `.cmd` shim (the only thing `which` can find on Windows) is what the resolver hands back —
    never the bare name that `CreateProcess` would choke on.
    """
    shim = r"C:\Users\me\AppData\Roaming\npm\codex.cmd"
    monkeypatch.setattr(config.shutil, "which", lambda cmd: shim if cmd == "codex" else None)
    assert config.resolve_agent_bin("codex", runtime="codex") == shim


def test_env_override_beats_PATH(only_path, monkeypatch):
    """`<RUNTIME>_BIN` / `<COMMAND>_BIN` is the escape hatch for an out-of-tree install."""
    _fake_cli(only_path, "codex")                       # on PATH…
    elsewhere = _fake_cli(only_path.parent / "opt", "codex-custom")
    monkeypatch.setenv("CODEX_BIN", str(elsewhere))     # …but the operator said otherwise
    assert config.resolve_agent_bin("codex", runtime="codex") == str(elsewhere)


def test_observatory_prefixed_override_also_works(only_path, monkeypatch):
    elsewhere = _fake_cli(only_path.parent / "opt", "codex-custom")
    monkeypatch.setenv("OBSERVATORY_CODEX_BIN", str(elsewhere))
    assert config.resolve_agent_bin("codex", runtime="codex") == str(elsewhere)


def test_a_declared_path_that_exists_is_never_re_pointed_at_PATH(only_path):
    """hermes/wavefront NAME their own launcher — a same-named binary on PATH must not win.

    The wavefront binary is the one the sandbox binds are pinned to, and the hermes wrapper execs
    its own venv; silently swapping either for a PATH namesake would be a wrong-binary bug that
    looks like a config change. So an EXISTING declared path outranks `which`.
    """
    decoy = _fake_cli(only_path, "hermes")
    declared = _fake_cli(only_path.parent / "real", "hermes")
    got = config.resolve_agent_bin(str(declared), runtime="hermes")
    assert got == str(declared) and got != str(decoy)


def test_a_declared_path_that_does_not_exist_falls_through_to_PATH(only_path):
    """…and on Windows/Mac that declared POSIX path does NOT exist, so it is a FALLBACK, not a
    dead end: the resolver keeps going and finds the real install."""
    real = _fake_cli(only_path, "hermes")
    absent = str(only_path.parent / "nowhere" / ".local" / "bin" / "hermes")
    assert config.resolve_agent_bin(absent, runtime="hermes") == str(real)


def test_unresolvable_stays_declared_it_never_substitutes(only_path):
    """Nothing on PATH and nothing in any known install dir → hand back what was declared and let
    the exec fail LOUDLY. A resolver that invents a binary is worse than one that fails."""
    assert config.resolve_agent_bin("codex", runtime="codex") == "codex"


# ============================================================ step 4: the known install dirs
# WHY: PATH is not a complete answer for a service. The vendor installers append their dir to the
# operator's SHELL RC, and nothing that starts a daemon (desktop launcher, systemd, cron) reads
# that file — so `codex` works in the operator's terminal and dies as "exec failed: ['codex']" in
# every spawned pane. Live occurrence: the V2 checkout, 2026-08-13, whose npm/nvm codex+opencode+
# qwen were invisible to its services while the same binaries ran fine in a shell.
def _nvm_dir(home: Path, version: str = "v24.13.0") -> Path:
    return home / ".nvm" / "versions" / "node" / version / "bin"


def test_an_npm_nvm_install_resolves_even_though_PATH_cannot_see_it(only_path, tmp_path):
    """The bug this step exists for: codex installed by `npm i -g` under nvm, PATH oblivious."""
    home = tmp_path / "home"
    installed = _fake_cli(_nvm_dir(home), "codex")
    assert config.resolve_agent_bin("codex", runtime="codex") == str(installed)


def test_PATH_still_wins_over_a_known_dir(only_path, tmp_path):
    """Step 4 is a FALLBACK, never a preference: what PATH says is still the answer."""
    on_path = _fake_cli(only_path, "codex")
    _fake_cli(_nvm_dir(tmp_path / "home"), "codex")
    assert config.resolve_agent_bin("codex", runtime="codex") == str(on_path)


def test_the_newest_node_version_wins(only_path, tmp_path):
    """nvm keeps every version it ever installed; the newest is the one the operator means.

    Sorted on the parsed version, not the string — `v10` must outrank `v9`, which a lexical sort
    gets backwards (and this machine will eventually cross that boundary).
    """
    home = tmp_path / "home"
    _fake_cli(_nvm_dir(home, "v9.9.9"), "codex")
    newest = _fake_cli(_nvm_dir(home, "v10.0.0"), "codex")
    assert config.resolve_agent_bin("codex", runtime="codex") == str(newest)


def test_a_pinned_search_path_is_answered_EXACTLY_no_fallback(only_path, tmp_path):
    """A caller that pins ``search_path`` asked a narrower question and must get a narrow answer.

    ``suite_control.agents.detect`` resolves twice — service PATH, then PATH + the install dirs —
    and the DIFFERENCE is what distinguishes "on PATH" from "installed where your PATH cannot see
    it". If step 4 also fired for a pinned path, both calls would succeed, the distinction would
    collapse, and the doctor would report a perfectly healthy CLI while spawns kept failing.
    """
    _fake_cli(_nvm_dir(tmp_path / "home"), "codex")
    empty = tmp_path / "empty"
    empty.mkdir()
    assert config.resolve_agent_bin("codex", runtime="codex", search_path=str(empty)) == "codex"


def test_the_operator_can_extend_the_known_dirs(only_path, tmp_path, monkeypatch):
    """``OBSERVATORY_AGENT_BIN_DIRS`` — the escape hatch for an install the contract never names."""
    odd = _fake_cli(tmp_path / "opt" / "weird", "codex")
    monkeypatch.setenv("OBSERVATORY_AGENT_BIN_DIRS", str(odd.parent))
    assert config.resolve_agent_bin("codex", runtime="codex") == str(odd)


# ------------------------------------------------------------ the three OSes
# We ship to Linux, macOS and Windows, and every one of these paths differs between them. The
# resolver must not need an `os.name` branch to be right on all three — it lists both families
# and lets "does this directory exist" decide, which is also what keeps WSL (a Linux process
# reading a Windows-shaped tree) working without a special case.
def test_a_toolchain_that_declares_its_own_home_wins_over_the_guessed_defaults(
        only_path, tmp_path, monkeypatch):
    """VOLTA_HOME/PNPM_HOME/BUN_INSTALL/npm_config_prefix: the tool telling us beats us guessing."""
    volta = _fake_cli(tmp_path / "volta_home" / "bin", "codex")
    monkeypatch.setenv("VOLTA_HOME", str(tmp_path / "volta_home"))
    assert config.resolve_agent_bin("codex", runtime="codex") == str(volta)


def test_fnm_macos_layout_resolves(only_path, tmp_path, monkeypatch):
    """fnm lives under ~/Library/Application Support on macOS and ~/.local/share on Linux.

    Driven through FNM_DIR so the assertion holds on the Linux box running these tests: the point
    is that the ``node-versions/<v>/installation/bin`` SHAPE is understood, not that a macOS-only
    path exists here.
    """
    root = tmp_path / "home" / "Library" / "Application Support" / "fnm"
    newest = _fake_cli(root / "node-versions" / "v24.1.0" / "installation" / "bin", "codex")
    _fake_cli(root / "node-versions" / "v20.0.0" / "installation" / "bin", "codex")
    monkeypatch.setenv("FNM_DIR", str(root))
    assert config.resolve_agent_bin("codex", runtime="codex") == str(newest)


def test_windows_style_percent_vars_expand_and_unset_ones_are_dropped(only_path, tmp_path,
                                                                     monkeypatch):
    """``%APPDATA%\\npm`` is how npm ships CLIs on Windows — and it must not leak a literal ``%``.

    On a machine where the variable is unset the entry has to vanish, not become a nonsense path
    like ``%APPDATA%/npm`` that ``is_dir()`` then quietly answers False for. Proving the DROP
    matters more than proving the hit: a stray literal would be a silent hole in the list.
    """
    appdata = tmp_path / "AppData" / "Roaming"
    installed = _fake_cli(appdata / "npm", "codex")
    monkeypatch.setenv("APPDATA", str(appdata))
    assert config.resolve_agent_bin("codex", runtime="codex") == str(installed)
    monkeypatch.delenv("APPDATA", raising=False)
    assert not any("%" in d for d in config.known_bin_dirs())
    assert config.resolve_agent_bin("codex", runtime="codex") == "codex"


def test_known_bin_dirs_returns_only_existing_dirs(only_path, tmp_path):
    """Callers search the list blindly, so a nonexistent dir must never reach them."""
    home = tmp_path / "home"
    real = _nvm_dir(home)
    real.mkdir(parents=True)
    (home / ".local" / "bin").mkdir(parents=True)
    dirs = config.known_bin_dirs()
    assert str(real) in dirs
    assert all(Path(d).is_dir() for d in dirs)
    assert str(home / ".grok" / "bin") not in dirs      # declared, but not installed here


def test_a_known_dir_hit_is_logged_never_silent(only_path, tmp_path, caplog):
    """Observability over silent fallback: the operator must be able to see WHICH dir answered."""
    _fake_cli(_nvm_dir(tmp_path / "home"), "codex")
    with caplog.at_level("WARNING"):
        config.resolve_agent_bin("codex", runtime="codex")
    assert any(".nvm" in rec.getMessage() and "PATH" in rec.getMessage()
               for rec in caplog.records)


# ============================================================ the argv seam
#: Every AI CLI the UI can spawn (the + buttons). The shell/utility kinds (bash/python/top/vim) are
#: NOT here: `/bin/bash` is a POSIX system path, not a guess about where someone installed a CLI.
_UI_AGENTS = ["claude", "codex", "opencode", "qwen", "antigravity", "grok", "hermes", "kimi"]


@pytest.mark.parametrize("runtime", _BARE_COMMAND_RUNTIMES)
def test_declared_runtimes_carry_no_hardcoded_path(runtime):
    """The crew runtimes are declared by COMMAND — no `/home/...`, no `~/.local/bin`, no separator.

    This is the guard that keeps the fix from rotting: the moment someone re-adds an absolute path
    to one of these, the portability we just bought is gone and this test says so.
    """
    declared = config.CREW_RUNTIMES[runtime][0]
    assert os.sep not in declared, f"{runtime} declares a PATH, not a command: {declared!r}"
    assert not declared.startswith("~")


@pytest.mark.parametrize("agent", _UI_AGENTS)
def test_declared_UI_agents_carry_no_hardcoded_path(agent):
    """…and so are the UI's spawn buttons — the half of the fix that was MISSED (round 3).

    `CREW_RUNTIMES` was fixed while `AGENT_ARGV` still declared `~/.local/bin/{grok,hermes,kimi}`,
    and `spawn_agent_pane` handed those straight to ptyd — so the + Grok / + Hermes / + Kimi buttons
    still died on Windows with the very FileNotFoundError this resolver exists to remove. The guard
    only parametrized over CREW_RUNTIMES, which is exactly why it slipped; now it covers both.
    """
    declared = config.AGENT_ARGV[agent][0]
    assert os.sep not in declared, f"{agent} declares a PATH, not a command: {declared!r}"
    assert not declared.startswith("~")


@pytest.mark.parametrize("agent", _UI_AGENTS)
def test_agent_argv_resolves_argv0_and_keeps_the_flags(agent, only_path):
    """The UI spawn seam resolves argv[0] and leaves the flags alone."""
    installed = _fake_cli(only_path, config.AGENT_ARGV[agent][0])
    argv = config.agent_argv(agent)
    assert argv[0] == str(installed)
    assert argv[1:] == config.AGENT_ARGV[agent][1:]


def test_spawn_agent_pane_hands_ptyd_a_resolved_binary(monkeypatch, only_path):
    """The seam itself: what the + buttons actually give ptyd is the RESOLVED executable.

    Pinning `config.agent_argv(...)` at the call site is the point — a test that asserted the raw
    `AGENT_ARGV[...]` entry (as this suite's did) PINS the hardcoded path as correct behaviour.
    A fake grok on the fixture's PATH, so the seam is proven on a machine without grok too.
    """
    from observatory import actions
    _fake_cli(only_path, config.AGENT_ARGV["grok"][0])
    seen = {}
    monkeypatch.setattr(actions.ptyd_client, "spawn",
                        lambda argv, cwd, **kw: seen.update(argv=list(argv)) or {"id": "sid"})
    assert actions.spawn_agent_pane("grok")["ok"]
    assert seen["argv"] == config.agent_argv("grok")
    assert Path(seen["argv"][0]).is_absolute(), "ptyd was handed a bare name, not a resolved binary"
    assert Path(seen["argv"][0]).name.startswith("grok")


@pytest.mark.parametrize("runtime", _BARE_COMMAND_RUNTIMES)
def test_crew_runtime_argv_resolves_argv0_and_keeps_the_flags(runtime, only_path):
    """The spawn/probe seam: argv[0] is resolved, the autonomous flags are untouched."""
    installed = _fake_cli(only_path, config.CREW_RUNTIMES[runtime][0])
    argv = config.crew_runtime_argv(runtime)
    assert argv[0] == str(installed)
    assert argv[1:] == config.CREW_RUNTIMES[runtime][1:]


@pytest.mark.parametrize("kind,seam,name", [
    ("interactive", "agent_argv", "claude"),
    ("autonomous", "crew_runtime_argv", "opencode"),
])
def test_an_operator_override_replaces_the_declared_flags(kind, seam, name, only_path, monkeypatch):
    """The lane 4a8712f added, in BOTH exec seams: an operator override supplies the argv TAIL and
    argv[0] is still resolved through PATH.

    This is the other half of the isolation above — the two are complements, not rivals. Without an
    override the code table declares the flags (tests above); with one, the override does, and
    neither may reach ptyd as a bare unresolved command name.
    """
    monkeypatch.setattr(config, "_spawn_command_override",
                        lambda k, n: ["overridden-bin", "--flag-from-settings"]
                        if (k, n) == (kind, name) else [])
    installed = _fake_cli(only_path, "overridden-bin")
    argv = getattr(config, seam)(name)
    assert argv[0] == str(installed), "an overridden argv[0] must still resolve through PATH"
    assert argv[1:] == ["--flag-from-settings"], "the operator's flags must reach the spawn verbatim"


def test_placeholder_runtime_is_never_resolved_into_a_real_spawn(only_path, monkeypatch):
    """A placeholder declares `crew-runtime-not-configured` ON PURPOSE — nothing on PATH may launder
    that into a spawnable binary. No runtime ships as a placeholder today (the plain `gemini` entry
    was removed — Antigravity covers Gemini — and kimi graduated to wired), so register a SYNTHETIC
    placeholder to keep pinning the never-resolve guarantee for any future not-yet-wired CLI."""
    monkeypatch.setattr(config, "CREW_RUNTIMES",
                        {**config.CREW_RUNTIMES, "notwired": ["crew-runtime-not-configured", "notwired"]})
    monkeypatch.setattr(config, "CREW_RUNTIME_PLACEHOLDERS",
                        config.CREW_RUNTIME_PLACEHOLDERS | {"notwired"})
    _fake_cli(only_path, "crew-runtime-not-configured")
    for runtime in sorted(config.CREW_RUNTIME_PLACEHOLDERS):
        assert config.crew_runtime_argv(runtime) == config.CREW_RUNTIMES[runtime]


def test_local_wavefront_still_resolves_to_its_venv_binary():
    """The sandbox binds are pinned to CREW_RUNTIMES['local'][0] — the resolver must not move it."""
    assert config.crew_runtime_argv("local")[0] == config.CREW_RUNTIMES["local"][0]


def test_wavefront_install_root_escapes_only_known_runtime_worktree_layouts():
    """Gitignored runtime venvs belong to the installation, never a train/crew worktree."""
    assert config._suite_install_root(Path("/opt/suite")) == Path("/opt/suite")
    assert config._suite_install_root(
        Path("/opt/suite/.train-worktrees/run-1")
    ) == Path("/opt/suite")
    assert config._suite_install_root(
        Path("/opt/suite/.crew-worktrees/run-2")
    ) == Path("/opt/suite")
    # Arbitrary external worktrees are not guessed at import time; the explicit
    # OBSERVATORY_WAVEFRONT_BIN override is the supported escape hatch.
    assert config._suite_install_root(
        Path("/tmp/external-worktree")
    ) == Path("/tmp/external-worktree")


# ============================================================ the startup guard, narrowed not holed
# `config.py` now calls `shutil.which`, and the startup self-check (`app._scan_ast_for_mutation`)
# used to ban the shutil MODULE outright — a PROXY rule for "no filesystem mutation", since shutil is
# mostly copy/move/rmtree. `which` mutates nothing (it reads $PATH and stats candidates), and it is
# the ONLY correct way to find a CLI on Windows, where it consults PATHEXT. So the guard was
# narrowed to exempt exactly `which`. These tests pin BOTH halves — the exemption AND the fact that
# it is the only one — because an unpinned exemption is how a guard quietly becomes a hole.

def test_the_startup_guard_still_bans_every_real_shutil_mutator():
    import app
    for attr in ("copy", "copy2", "copytree", "move", "rmtree", "chown", "make_archive", "copyfile"):
        src = f"import shutil\nshutil.{attr}('a', 'b')\n"
        offences = app._scan_ast_for_mutation(Path("fake.py"), src)
        assert offences, f"shutil.{attr}() must still trip the startup self-check"


def test_the_startup_guard_permits_the_pure_query():
    import app
    assert app._scan_ast_for_mutation(Path("fake.py"), "import shutil\nshutil.which('codex')\n") == []
    assert app._READONLY_SHUTIL_ATTRS == {"which"}, "the exemption is `which` and nothing else"


def test_config_passes_the_startup_self_check_it_ships_with():
    """The real file, the real scan — config.py must not be a build that refuses to start."""
    import app
    p = app._PKG_ROOT / "observatory" / "config.py"
    assert app._scan_ast_for_mutation(p, p.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("runtime", _BARE_COMMAND_RUNTIMES)
def test_the_real_clis_resolve_on_this_machine(runtime, cli_installed):
    """Sanity, live: every goal runtime resolves to a binary that EXISTS here (no fake PATH).

    Proves the resolver is not merely internally consistent — it finds the actual installs, which
    is what the crew spawn and the calibration probes depend on. A CLI this machine does not have
    (a CI runner has none) skips by name; "installed" is decided WITHOUT the resolver, so a
    resolver that stops finding an install still fails here.
    """
    bare = config.CREW_RUNTIMES[runtime][0]
    if not cli_installed(bare):
        pytest.skip(f"{bare} is not installed on this machine")
    got = config.crew_runtime_argv(runtime)[0]
    assert shutil.which(got), f"{runtime} did not resolve to an executable: {got!r}"

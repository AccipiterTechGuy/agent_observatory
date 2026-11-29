"""The agent-CLI install step: selection, TTY gating, idempotence, blast radius.

NOTHING here touches the network or runs a vendor installer. Detection is steered by
building a fake recipe table over ``tmp_path`` (so "installed" and "missing" are real
filesystem facts, not mocks of the code under test), and execution is steered through
the installer's ONE process seam, ``suite_control.agents._run_recipe``.

The four properties these tests exist to hold down:

* a headless run NEVER prompts and, absent an explicit selection, installs nothing —
  ``.github/workflows/suitectl.yml`` runs the installer headless and a blocking prompt
  there is a hard failure;
* an already-present CLI is skipped, not reinstalled, so re-running is a clean no-op;
* a failing agent CLI never fails the tier that ran it;
* the recipe table and ``docs/agent-cli-install.md`` describe the same thing.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from suite_control import agents
from suite_control.config import load_config
from suite_control.manifest import Manifest

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "agent-cli-install.md"


# --------------------------------------------------------------------------- #
# helpers                                                                       #
# --------------------------------------------------------------------------- #
def _executable(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\necho fake 1.2.3\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _recipe(runtime: str, *, bin_dir: Path, needs=(), installable=True) -> agents.AgentRecipe:
    return agents.AgentRecipe(
        runtime=runtime, command=f"suitectl-fake-{runtime}", label=f"Fake {runtime}",
        method=f"fake-install {runtime}", source="https://example.invalid/docs",
        bin_dir=str(bin_dir), needs=needs, auth=f"run `{runtime} login`",
        installable=installable,
        unsupported_reason="" if installable else "in-repo harness",
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A suite root with a controlled PATH and a three-runtime recipe table.

    ``onpath`` is already installed on PATH, ``offpath`` is installed only in its own
    vendor dir (the opencode/kimi shape), and ``absent`` is missing.
    """
    path_dir = tmp_path / "path-bin"
    vendor_dir = tmp_path / "vendor-bin"
    path_dir.mkdir()
    vendor_dir.mkdir()
    _executable(path_dir, "suitectl-fake-onpath")
    _executable(vendor_dir, "suitectl-fake-offpath")
    table = {
        "onpath": _recipe("onpath", bin_dir=path_dir),
        "offpath": _recipe("offpath", bin_dir=vendor_dir),
        "absent": _recipe("absent", bin_dir=tmp_path / "nowhere"),
    }
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    monkeypatch.setattr(agents, "crew_runtimes", lambda: tuple(table))
    # An env override would win over PATH inside resolve_agent_bin; keep the fixture's
    # answer a pure function of the filesystem.
    for runtime in table:
        for var in (f"SUITECTL_FAKE_{runtime.upper()}_BIN", f"{runtime.upper()}_BIN"):
            monkeypatch.delenv(var, raising=False)
            monkeypatch.delenv(f"OBSERVATORY_{var}", raising=False)
    config = load_config(tmp_path, environ={"PATH": str(path_dir)})
    return SimpleNamespace(config=config, root=tmp_path, path_dir=path_dir,
                           vendor_dir=vendor_dir, table=table)


class _Runner:
    """Stands in for ``_run_recipe``; optionally 'installs' by creating the binary."""

    def __init__(self, *, code: int = 0, creates: dict[str, Path] | None = None):
        self.code = code
        self.creates = creates or {}
        self.calls: list[dict] = []

    def __call__(self, argv, *, env, cwd, log, timeout):
        self.calls.append({"argv": argv, "env": env, "cwd": cwd,
                           "log": log, "timeout": timeout})
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        Path(log).write_text("fake installer output\n", encoding="utf-8")
        for name, directory in self.creates.items():
            _executable(directory, name)
        return self.code, ""


def _installer(world, runner=None, **kwargs):
    return agents.AgentInstaller(world.config, output=lambda *_: None,
                                 runner=runner or _Runner(), **kwargs)


def _by_runtime(result) -> dict[str, agents.AgentResult]:
    return {item.runtime: item for item in result.results}


# --------------------------------------------------------------------------- #
# the doc IS the contract                                                       #
# --------------------------------------------------------------------------- #
def test_every_crew_runtime_has_a_recipe_and_a_documented_row():
    """A runtime the dashboard can spawn but the doc never sourced is the exact failure
    this card exists to prevent: a button that fails with nothing telling the operator
    how to fix it."""
    sys.path.insert(0, str(ROOT))
    from agent_observatory.observatory.config import CREW_RUNTIMES

    doc = DOC.read_text(encoding="utf-8")
    for runtime in CREW_RUNTIMES:
        assert runtime in agents.AGENT_RECIPES, f"{runtime} has no install recipe"
        assert f"| `{runtime}` |" in doc, f"{runtime} has no row in {DOC.name}"


def test_recipes_and_the_doc_state_the_same_commands():
    """The doc is the contract and AGENT_RECIPES implements it; drift between them is
    how an unsourced, invented command gets shipped."""
    doc = DOC.read_text(encoding="utf-8")
    for recipe in agents.AGENT_RECIPES.values():
        if not recipe.installable:
            continue
        # The doc escapes the shell pipe for its markdown table.
        assert recipe.method.replace("|", r"\|") in doc, f"{recipe.runtime}: method not documented"
        assert recipe.source in doc, f"{recipe.runtime}: source URL not documented"
        assert recipe.bin_dir in doc, f"{recipe.runtime}: install dir not documented"


def test_the_step_has_no_sudo_path_at_all():
    """`never require root and never sudo silently`. Not a style check: a recipe or a
    helper that escalates would do it invisibly, inside a subprocess this test is the
    only thing standing in front of."""
    for recipe in agents.AGENT_RECIPES.values():
        assert "sudo" not in recipe.method
        assert not any("sudo" in key or "sudo" in value for key, value in recipe.env)
    # The shell line the step actually executes is derived from `method` and nothing
    # else, so proving it here covers every runtime at once.
    for recipe in agents.AGENT_RECIPES.values():
        assert "sudo" not in f"set -o pipefail; {recipe.method}"
    # `sudo` survives in this module only as prose (the hermes warning) and as the
    # environment variable the root-via-sudo REFUSAL reads.
    source = Path(agents.__file__).read_text(encoding="utf-8")
    assert 'subprocess' not in source.split("def privilege_refusal")[1].split("def ")[0]
    assert "SUDO_USER" in source


# --------------------------------------------------------------------------- #
# detection                                                                     #
# --------------------------------------------------------------------------- #
def test_detection_separates_on_path_off_path_and_missing(world):
    statuses = {s.runtime: s for s in _installer(world).detect()}
    assert statuses["onpath"].state == "installed"
    assert statuses["onpath"].on_path is True
    # The opencode/kimi/grok shape: present, but a bare PATH probe would call it missing.
    assert statuses["offpath"].state == "installed-off-path"
    assert statuses["offpath"].on_path is False
    assert statuses["offpath"].path == str(world.vendor_dir / "suitectl-fake-offpath")
    assert statuses["absent"].state == "missing"
    assert statuses["absent"].path == ""


def _fake_nvm(root: Path, monkeypatch, command: str) -> Path:
    """An nvm-style install under a redirected HOME, with the real machine's env neutralised.

    Clearing the toolchain vars is not housekeeping — they legitimately OUTRANK HOME (a tool that
    exports its own home is telling us where it lives), so a developer machine with NVM_DIR set
    would otherwise answer from ``/home/<user>/.nvm`` and the assertion would test nothing.
    """
    for var in ("NVM_DIR", "NVM_HOME", "FNM_DIR", "VOLTA_HOME", "PNPM_HOME", "BUN_INSTALL",
                "OPENCODE_INSTALL_DIR", "XDG_BIN_DIR", "npm_config_prefix", "NPM_CONFIG_PREFIX",
                "OBSERVATORY_AGENT_BIN_DIRS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(root))
    return _executable(root / ".nvm" / "versions" / "node" / "v24.13.0" / "bin", command)


def test_an_npm_nvm_install_is_off_path_NOT_missing(world, monkeypatch):
    """The live bug (V2 checkout, 2026-08-13): codex/opencode/qwen are npm packages, so the
    operator very often has them under an nvm-managed node — a directory NO recipe names.

    Detection used to search PATH plus the recipe dirs only, so it called those installs
    "missing" and offered to install a SECOND copy, while the spawn buttons failed with
    "exec failed: ['codex']". Both halves now consult ``known_bin_dirs`` — the resolver's own
    fallback list — so the doctor and the launcher agree about where a CLI is.
    """
    # "absent" is the fixture's runtime with no install anywhere — give it only an nvm one.
    installed = _fake_nvm(world.root / "home", monkeypatch, "suitectl-fake-absent")

    status = {s.runtime: s for s in _installer(world).detect()}["absent"]
    assert status.state == "installed-off-path", "an nvm install must not read as missing"
    assert status.path == str(installed)


def test_the_off_path_advice_names_the_dir_it_was_ACTUALLY_found_in(world, monkeypatch):
    """Advice pointing at the recipe's dir would be worse than none: the operator adds
    ``~/.local/bin`` to extra_path, nothing changes, and the report still says off-PATH."""
    installed = _fake_nvm(world.root / "home", monkeypatch, "suitectl-fake-absent")

    line = next(l for l in agents.format_report(_installer(world).detect())
                if "absent" in l and "installed-off-path" in l)
    assert str(installed.parent) in line
    assert "nowhere" not in line, "must not name the recipe's declared dir instead"


def test_recipe_bin_dirs_carries_the_resolvers_own_fallback_list(monkeypatch, tmp_path):
    """One contract, not two: whatever a spawn would search, detection searches too."""
    _fake_nvm(tmp_path, monkeypatch, "suitectl-fake-anything")
    dirs = agents.recipe_bin_dirs()
    assert agents.known_bin_dirs(), "the resolver's fallback list must not be empty here"
    for extra in agents.known_bin_dirs():
        assert extra in dirs


def test_detection_never_installs_anything(world):
    runner = _Runner()
    _installer(world, runner).detect(probe=True)
    assert runner.calls == []


def test_the_in_repo_runtime_is_reported_but_never_installed(world, monkeypatch):
    table = dict(world.table)
    table["local"] = _recipe("local", bin_dir=world.root / "nowhere", installable=False)
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    monkeypatch.setattr(agents, "crew_runtimes", lambda: tuple(table))
    result = _installer(world, _Runner()).install("all")
    assert "local" not in _by_runtime(result), "`all` must not select a non-installable runtime"

    runner = _Runner()
    item = _by_runtime(_installer(world, runner).install("local"))["local"]
    assert (item.action, item.ok) == ("unsupported", True)
    assert runner.calls == [], "naming it explicitly must still run no installer"


def test_the_real_table_covers_every_runtime_the_dashboard_spawns():
    statuses = agents.known_runtimes()
    assert set(agents.AGENT_RECIPES) <= set(statuses)
    assert "kimi" in statuses and "local" in statuses


# --------------------------------------------------------------------------- #
# selection                                                                     #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("spec,expected", [
    (None, []),
    ("", []),
    ("all", ["all"]),
    ("None", ["none"]),
    ("claude,codex", ["claude", "codex"]),
    (["claude", "codex,qwen"], ["claude", "codex", "qwen"]),
    ("claude, claude ,CODEX", ["claude", "codex"]),
])
def test_spec_parsing(spec, expected):
    assert agents.parse_spec(spec) == expected


def test_select_understands_all_none_and_command_aliases(world):
    statuses = _installer(world).detect()
    assert agents.select(statuses, [])[0] == []
    assert agents.select(statuses, ["none"])[0] == []
    assert agents.select(statuses, ["all", "onpath"])[0] == ["onpath", "offpath", "absent"]
    assert agents.select(statuses, ["absent"])[0] == ["absent"]
    # named by COMMAND rather than runtime key (the antigravity/agy case)
    assert agents.select(statuses, ["suitectl-fake-absent"])[0] == ["absent"]
    assert agents.select(statuses, ["nope"]) == ([], ["nope"])


def test_an_unknown_name_fails_but_never_swallows_the_names_beside_it(world):
    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    result = _installer(world, runner).install("absent,nope")
    assert _by_runtime(result)["absent"].action == "installed"
    assert _by_runtime(result)["nope"].action == "failed"
    assert result.ok is False


# --------------------------------------------------------------------------- #
# TTY gating — the hard constraint: a headless run must never block             #
# --------------------------------------------------------------------------- #
def _explode(*_args, **_kwargs):
    raise AssertionError("a prompt was issued without a TTY")


def test_ask_without_a_tty_prompts_nothing_and_installs_nothing(world, monkeypatch):
    monkeypatch.setattr(agents, "_is_tty", lambda: False)
    runner = _Runner()
    result = _installer(world, runner).install("ask", ask=_explode)
    assert result.results == []
    assert result.ok is True
    assert runner.calls == []


def test_no_selection_at_all_prompts_nothing_and_installs_nothing(world, monkeypatch):
    """A bare `./install.sh` reaches this with spec=None: agent CLIs stay opt-in."""
    monkeypatch.setattr(agents, "_is_tty", lambda: True)
    runner = _Runner()
    for spec in (None, "", "none"):
        result = _installer(world, runner).install(spec, ask=_explode)
        assert result.results == []
    assert runner.calls == []


def test_an_explicit_headless_selection_still_installs_without_a_tty(world, monkeypatch):
    monkeypatch.setattr(agents, "_is_tty", lambda: False)
    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    result = _installer(world, runner).install("absent", ask=_explode)
    assert _by_runtime(result)["absent"].action == "installed"


def test_interactive_prompt_offers_select_all_and_per_cli_choice(world, monkeypatch):
    monkeypatch.setattr(agents, "_is_tty", lambda: True)
    statuses = _installer(world).detect()

    assert agents.prompt_selection(statuses, output=lambda *_: None,
                                   ask=lambda _p: "a") == ["absent"]
    assert agents.prompt_selection(statuses, output=lambda *_: None,
                                   ask=lambda _p: "absent") == ["absent"]
    replies = iter(["e", "y"])
    assert agents.prompt_selection(statuses, output=lambda *_: None,
                                   ask=lambda _p: next(replies)) == ["absent"]
    replies = iter(["e", "n"])
    assert agents.prompt_selection(statuses, output=lambda *_: None,
                                   ask=lambda _p: next(replies)) == []


@pytest.mark.parametrize("reply", ["", "n", "no", "  ", "gibberish"])
def test_anything_that_is_not_an_explicit_yes_selects_nothing(world, reply):
    statuses = _installer(world).detect()
    assert agents.prompt_selection(statuses, output=lambda *_: None,
                                   ask=lambda _p: reply) == []


def test_eof_and_interrupt_at_the_prompt_select_nothing(world):
    statuses = _installer(world).detect()
    for boom in (EOFError, KeyboardInterrupt):
        def ask(_prompt, exc=boom):
            raise exc()
        assert agents.prompt_selection(statuses, output=lambda *_: None, ask=ask) == []


# --------------------------------------------------------------------------- #
# idempotence                                                                   #
# --------------------------------------------------------------------------- #
def test_an_already_present_cli_is_skipped_not_reinstalled(world):
    runner = _Runner()
    result = _installer(world, runner).install("onpath,offpath")
    assert [item.action for item in result.results] == ["skipped", "skipped"]
    assert all(item.ok for item in result.results)
    assert runner.calls == [], "a present CLI must not be handed to a vendor installer"


def test_re_running_the_same_selection_is_a_clean_no_op(world):
    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    first = _installer(world, runner).install("all")
    assert _by_runtime(first)["absent"].action == "installed"
    assert len(runner.calls) == 1

    manifest = world.root / ".suite_manifest.json"
    stamp = manifest.stat().st_mtime_ns

    second = _installer(world, runner).install("all")
    assert {item.action for item in second.results} == {"skipped"}
    assert len(runner.calls) == 1, "the second run must run no installer at all"
    assert second.ok is True
    assert manifest.stat().st_mtime_ns == stamp, "a no-op must not rewrite the manifest"


def test_a_no_op_run_does_not_even_create_a_manifest(world):
    _installer(world, _Runner()).install("onpath")
    assert not (world.root / ".suite_manifest.json").exists()


def test_dry_run_reports_the_command_and_executes_nothing(world):
    runner = _Runner()
    result = _installer(world, runner).install("all", dry_run=True)
    assert _by_runtime(result)["absent"].action == "would-install"
    assert _by_runtime(result)["absent"].detail == "fake-install absent"
    assert runner.calls == []
    assert not (world.root / ".suite_manifest.json").exists()


# --------------------------------------------------------------------------- #
# the ~/.local/bin link — an off-PATH install is installed and still unusable    #
# --------------------------------------------------------------------------- #
@pytest.fixture
def local_bin(tmp_path, monkeypatch):
    """A fake ``~/.local/bin`` that is genuinely on the config's PATH."""
    home = tmp_path / "home"
    directory = home / ".local" / "bin"
    directory.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    return directory


def test_an_off_path_install_is_linked_into_local_bin(tmp_path, monkeypatch, local_bin):
    vendor = tmp_path / "vendor-bin"
    table = {"offpath": _recipe("offpath", bin_dir=vendor)}
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    monkeypatch.setattr(agents, "crew_runtimes", lambda: tuple(table))
    config = load_config(tmp_path, environ={"PATH": str(local_bin)})
    runner = _Runner(creates={"suitectl-fake-offpath": vendor})

    result = agents.AgentInstaller(config, output=lambda *_: None, runner=runner).install("all")
    item = _by_runtime(result)["offpath"]
    link = local_bin / "suitectl-fake-offpath"
    assert item.action == "installed"
    assert link.is_symlink() and link.resolve() == (vendor / "suitectl-fake-offpath").resolve()
    entry = Manifest.load(tmp_path).agent_clis()["offpath"]
    assert entry["shim"] == str(link)
    assert entry["on_path"] is True, "after linking, the CLI really is on PATH"


def test_the_link_is_reported_as_shim_to_vendor_target_not_to_itself(
        tmp_path, monkeypatch, local_bin):
    """`shim -> target`, never `shim -> shim`.

    The post-install probe re-resolves through PATH, so once the link exists it finds
    the link — and the operator was shown `/home/x/.local/bin/opencode ->
    /home/x/.local/bin/opencode`, which reads like a broken symlink loop. The real
    target must survive the re-detect, in the printed line and in the manifest.
    """
    vendor = tmp_path / "vendor-bin"
    table = {"offpath": _recipe("offpath", bin_dir=vendor)}
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    monkeypatch.setattr(agents, "crew_runtimes", lambda: tuple(table))
    config = load_config(tmp_path, environ={"PATH": str(local_bin)})
    runner = _Runner(creates={"suitectl-fake-offpath": vendor})

    item = _by_runtime(agents.AgentInstaller(
        config, output=lambda *_: None, runner=runner).install("all"))["offpath"]
    link = local_bin / "suitectl-fake-offpath"
    target = vendor / "suitectl-fake-offpath"

    assert f"(linked onto PATH: {link} -> {target})" in item.detail
    assert f"{link} -> {link}" not in item.detail, "self-referential — the bug"
    assert item.path == str(target)
    assert Manifest.load(tmp_path).agent_clis()["offpath"]["path"] == str(target)


def test_a_re_run_links_a_cli_that_was_already_installed_off_path(tmp_path, monkeypatch, local_bin):
    """A machine that installed opencode/kimi before this step existed, or with
    --no-link, must be repairable by re-running the same selection."""
    vendor = tmp_path / "vendor-bin"
    _executable(vendor, "suitectl-fake-offpath")
    table = {"offpath": _recipe("offpath", bin_dir=vendor)}
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    monkeypatch.setattr(agents, "crew_runtimes", lambda: tuple(table))
    config = load_config(tmp_path, environ={"PATH": str(local_bin)})
    runner = _Runner()

    item = _by_runtime(agents.AgentInstaller(
        config, output=lambda *_: None, runner=runner).install("offpath"))["offpath"]
    assert item.action == "skipped", "still a no-op: no download, no vendor installer"
    assert runner.calls == []
    assert (local_bin / "suitectl-fake-offpath").is_symlink()


def test_no_link_leaves_the_cli_where_the_vendor_put_it(tmp_path, monkeypatch, local_bin):
    vendor = tmp_path / "vendor-bin"
    table = {"offpath": _recipe("offpath", bin_dir=vendor)}
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    monkeypatch.setattr(agents, "crew_runtimes", lambda: tuple(table))
    config = load_config(tmp_path, environ={"PATH": str(local_bin)})
    runner = _Runner(creates={"suitectl-fake-offpath": vendor})

    result = agents.AgentInstaller(config, output=lambda *_: None,
                                   runner=runner).install("all", link=False)
    assert "NOT on your PATH" in _by_runtime(result)["offpath"].detail
    assert not (local_bin / "suitectl-fake-offpath").exists()


def test_an_existing_command_in_local_bin_is_never_overwritten(tmp_path, monkeypatch, local_bin):
    """Whoever put it there — the operator, another install — it stays."""
    vendor = tmp_path / "vendor-bin"
    theirs = _executable(local_bin, "suitectl-fake-offpath")
    theirs.write_text("#!/bin/sh\necho operator's own\n", encoding="utf-8")
    table = {"offpath": _recipe("offpath", bin_dir=vendor)}
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    monkeypatch.setattr(agents, "crew_runtimes", lambda: tuple(table))
    config = load_config(tmp_path, environ={"PATH": str(local_bin)})

    agents.AgentInstaller(config, output=lambda *_: None,
                          runner=_Runner()).install("offpath")
    assert not theirs.is_symlink()
    assert "operator's own" in theirs.read_text(encoding="utf-8")


def test_nothing_is_linked_when_local_bin_is_not_already_on_path(tmp_path, monkeypatch, local_bin):
    """Inventing a new PATH entry is not the installer's to do: a link into a directory
    the services never search would fix nothing while looking like it had."""
    vendor = tmp_path / "vendor-bin"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    table = {"offpath": _recipe("offpath", bin_dir=vendor)}
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    monkeypatch.setattr(agents, "crew_runtimes", lambda: tuple(table))
    config = load_config(tmp_path, environ={"PATH": str(elsewhere)})
    runner = _Runner(creates={"suitectl-fake-offpath": vendor})

    result = agents.AgentInstaller(config, output=lambda *_: None, runner=runner).install("all")
    assert _by_runtime(result)["offpath"].action == "installed"
    assert list(local_bin.iterdir()) == []


def test_an_on_path_install_is_never_linked(world):
    """No shim for a CLI that already resolves — the link exists to fix reachability,
    not to duplicate every binary."""
    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    _installer(world, runner).install("absent")
    entry = Manifest.load(world.root).agent_clis()["absent"]
    assert entry["shim"] == "" and entry["on_path"] is True


# --------------------------------------------------------------------------- #
# failure handling                                                              #
# --------------------------------------------------------------------------- #
def test_a_missing_prerequisite_is_named_and_nothing_is_executed(world, monkeypatch):
    table = dict(world.table)
    table["absent"] = agents.AgentRecipe(
        runtime="absent", command="suitectl-fake-absent", label="Fake",
        method="fake-install absent", bin_dir=str(world.root / "nowhere"),
        needs=(("suitectl-no-such-tool-a", "suitectl-no-such-tool-b"),))
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    runner = _Runner()
    item = _by_runtime(_installer(world, runner).install("absent"))["absent"]
    assert item.ok is False and item.action == "failed"
    assert "suitectl-no-such-tool-a or suitectl-no-such-tool-b" in item.detail
    assert runner.calls == []


def test_a_nonzero_installer_is_a_failure_and_stops_nothing_else(world):
    runner = _Runner(code=3)
    result = _installer(world, runner).install("absent,onpath")
    assert _by_runtime(result)["absent"].action == "failed"
    assert "exited 3" in _by_runtime(result)["absent"].detail
    assert _by_runtime(result)["onpath"].action == "skipped"


def test_installer_exit_zero_but_no_binary_is_still_a_failure(world):
    """The honesty check: a vendor script that succeeds without leaving a usable
    command must not be recorded as an install."""
    runner = _Runner(code=0)                       # creates nothing
    item = _by_runtime(_installer(world, runner).install("absent"))["absent"]
    assert item.ok is False and item.action == "failed"
    assert "still does not resolve" in item.detail
    assert Manifest.load(world.root).agent_clis() == {}


def test_all_is_best_effort_but_a_named_selection_is_strict(world):
    runner = _Runner(code=1)
    assert _installer(world, runner).install("all").ok is True
    assert _installer(world, runner).install("absent").ok is False


def test_root_via_sudo_is_refused_rather_than_installing_into_root(world, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setenv("SUDO_USER", "someone")
    runner = _Runner()
    result = _installer(world, runner).install("absent")
    assert _by_runtime(result)["absent"].action == "refused"
    assert runner.calls == []


# --------------------------------------------------------------------------- #
# recording                                                                     #
# --------------------------------------------------------------------------- #
def test_a_successful_install_is_logged_and_recorded_in_the_manifest(world):
    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    result = _installer(world, runner).install("absent")
    item = _by_runtime(result)["absent"]
    assert item.action == "installed"

    log = world.root / ".suite_install_logs" / "agent.absent.log"
    assert log.is_file() and item.log == str(log)

    entry = Manifest.load(world.root).agent_clis()["absent"]
    assert entry["method"] == "fake-install absent"
    assert entry["path"] == str(world.path_dir / "suitectl-fake-absent")
    assert entry["version"] == "fake 1.2.3"
    assert entry["on_path"] is True
    assert entry["auth"] == "run `absent login`"
    assert entry["installed_at"]


def test_the_manifest_never_claims_to_own_an_agent_cli(world):
    """Agent CLIs live in the operator's home under each vendor's layout and are shared
    with everything else on the machine — `suitectl uninstall` must never delete them."""
    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    _installer(world, runner).install("absent")
    manifest = Manifest.load(world.root)
    assert manifest.agent_clis()
    assert manifest.owned_paths() == []


def test_a_failed_install_is_logged_but_not_recorded_as_installed(world):
    runner = _Runner(code=2)
    _installer(world, runner).install("absent")
    assert (world.root / ".suite_install_logs" / "agent.absent.log").is_file()
    assert Manifest.load(world.root).agent_clis() == {}


def test_doctor_reports_the_agent_clis_through_the_same_detection(world):
    from suite_control.manager import SuiteManager

    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    _installer(world, runner).install("absent")
    report = SuiteManager(world.config, output=lambda *_: None).doctor()
    states = {row["runtime"]: row for row in report["agent_clis"]}
    assert states["absent"]["state"] == "installed"
    assert states["offpath"]["state"] == "installed-off-path"
    assert states["absent"]["recorded"]["method"] == "fake-install absent"
    # the historical `clis` shape (command -> path or "missing") is preserved
    assert report["clis"]["suitectl-fake-onpath"].endswith("suitectl-fake-onpath")


# --------------------------------------------------------------------------- #
# the process contract — why a vendor script cannot hang us                     #
# --------------------------------------------------------------------------- #
def test_recipes_run_with_no_stdin_no_controlling_terminal_and_a_timeout(tmp_path, monkeypatch):
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(agents.subprocess, "run", fake_run)
    log = tmp_path / "agent.fake.log"
    code, detail = agents._run_recipe(["bash", "-c", "true"], env={"A": "B"},
                                      cwd=str(tmp_path), log=log, timeout=12.0)
    assert (code, detail) == (0, "")
    assert captured["stdin"] is subprocess.DEVNULL
    # No controlling terminal => a vendor script's `: </dev/tty` probe FAILS instead of
    # blocking, so it takes its own non-interactive default.
    assert captured["start_new_session"] is True
    assert captured["timeout"] == 12.0
    assert captured["check"] is False


def test_a_hanging_recipe_is_killed_and_reported_not_waited_on(tmp_path, monkeypatch):
    def fake_run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(agents.subprocess, "run", fake_run)
    code, detail = agents._run_recipe(["bash", "-c", "sleep 9999"], env={},
                                      cwd=str(tmp_path), log=tmp_path / "x.log", timeout=5.0)
    assert code == 124 and "timed out after 5s" in detail


def test_the_pipeline_is_run_under_pipefail_so_a_failed_download_is_a_failure(world):
    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    _installer(world, runner).install("absent")
    argv = runner.calls[0]["argv"]
    assert argv[0].endswith("bash") and argv[1] == "-c"
    assert argv[2] == "set -o pipefail; fake-install absent"


def test_each_recipes_non_interactive_switches_reach_the_environment(world, monkeypatch):
    table = dict(world.table)
    table["absent"] = agents.AgentRecipe(
        runtime="absent", command="suitectl-fake-absent", label="Fake",
        method="fake-install absent", bin_dir=str(world.path_dir),
        env=(("CODEX_NON_INTERACTIVE", "1"),))
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    _installer(world, runner).install("absent")
    assert runner.calls[0]["env"]["CODEX_NON_INTERACTIVE"] == "1"
    assert runner.calls[0]["env"]["DEBIAN_FRONTEND"] == "noninteractive"


def test_a_recipe_that_changes_the_machine_says_so_before_it_runs(world, monkeypatch):
    """`never silently`: a note is disclosed at the point of action AND on --dry-run,
    which is the command an operator runs precisely to find out what they are in for."""
    table = dict(world.table)
    table["absent"] = agents.AgentRecipe(
        runtime="absent", command="suitectl-fake-absent", label="Fake",
        method="fake-install absent", bin_dir=str(world.path_dir),
        note="puts a compiler on your PATH")
    monkeypatch.setattr(agents, "AGENT_RECIPES", table)
    for dry in (True, False):
        lines: list[str] = []
        agents.AgentInstaller(world.config, output=lines.append,
                              runner=_Runner(creates={"suitectl-fake-absent": world.path_dir})
                              ).install("absent", dry_run=dry)
        assert any("note — puts a compiler on your PATH" in line for line in lines), dry


def test_the_hermes_recipe_discloses_that_it_installs_node():
    """It is the one recipe that changes what OTHER tooling on this machine sees: it
    force-links node/npm/npx into ~/.local/bin. Verified live 2026-08-01."""
    note = agents.AGENT_RECIPES["hermes"].note
    assert "node" in note and "~/.local/bin" in note
    doc = DOC.read_text(encoding="utf-8")
    assert "~/.hermes/node/" in doc and "force-link" in doc


def test_the_real_recipes_carry_the_documented_non_interactive_switches():
    """Both vendor scripts that prompt via /dev/tty are given their own opt-out."""
    assert dict(agents.AGENT_RECIPES["codex"].env)["CODEX_NON_INTERACTIVE"] == "1"
    assert "--non-interactive" in agents.AGENT_RECIPES["hermes"].method
    # The legacy kimi URL prompts on a TTY and headless installs the WRONG tool.
    assert "kimi-code/install.sh" in agents.AGENT_RECIPES["kimi"].method


def test_a_vendor_script_cannot_litter_the_repo_root(world):
    runner = _Runner(creates={"suitectl-fake-absent": world.path_dir})
    _installer(world, runner).install("absent")
    workdir = Path(runner.calls[0]["cwd"])
    assert workdir.parent == world.root / ".suite_install_logs"
    assert not workdir.exists(), "the scratch cwd must be removed after the recipe runs"


# --------------------------------------------------------------------------- #
# blast radius: an agent CLI never fails the suite install                      #
# --------------------------------------------------------------------------- #
def _suitectl():
    sys.path.insert(0, str(ROOT))
    import suitectl
    return suitectl


def test_a_failing_agent_cli_never_fails_the_tier_install(tmp_path, monkeypatch, capsys):
    suitectl = _suitectl()
    calls: list = []

    class _StubTierInstaller:
        def __init__(self, config, *, manager=None, output=print):
            pass

        def install(self, tiers, *, offline=False, strict=False):
            calls.append(("tiers", tiers))
            return SimpleNamespace(ok=True, core_ok=True)

    monkeypatch.setattr("suite_control.install.Installer", _StubTierInstaller)
    monkeypatch.setattr(agents, "_is_tty", lambda: False)
    monkeypatch.setattr(agents, "AGENT_RECIPES",
                        {"absent": _recipe("absent", bin_dir=tmp_path / "nowhere")})
    monkeypatch.setattr(agents, "crew_runtimes", lambda: ("absent",))
    monkeypatch.setattr(agents, "_run_recipe",
                        lambda *a, **k: (1, "vendor is down"))

    rc = suitectl.main(["--root", str(tmp_path), "install", "--tier", "core", "--agents", "absent"])
    assert rc == 0, "an optional agent CLI must never fail the suite install"
    assert calls == [("tiers", ["core"])]
    assert "FAILED" in capsys.readouterr().out


def test_a_bare_install_runs_no_agent_step_at_all(tmp_path, monkeypatch):
    suitectl = _suitectl()

    class _StubTierInstaller:
        def __init__(self, config, *, manager=None, output=print):
            pass

        def install(self, tiers, *, offline=False, strict=False):
            return SimpleNamespace(ok=True, core_ok=True)

    monkeypatch.setattr("suite_control.install.Installer", _StubTierInstaller)
    # Neither spelling may reach a vendor installer or a prompt: agent CLIs are opt-in,
    # and `--no-agents` is the same no-op said out loud.
    monkeypatch.setattr(agents, "_run_recipe", _explode)
    monkeypatch.setattr(agents, "_is_tty", _explode)
    assert suitectl.main(["--root", str(tmp_path), "install", "--tier", "core"]) == 0
    assert suitectl.main(["--root", str(tmp_path), "install", "--tier", "core",
                          "--no-agents"]) == 0
    assert not (tmp_path / ".suite_install_logs").exists()


def test_agents_without_a_selection_only_reports(tmp_path, monkeypatch, capsys):
    suitectl = _suitectl()
    monkeypatch.setattr(agents.AgentInstaller, "install", _explode)
    assert suitectl.main(["--root", str(tmp_path), "agents"]) == 0
    assert "agent CLIs:" in capsys.readouterr().out

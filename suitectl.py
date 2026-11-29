#!/usr/bin/env python3
"""Cross-platform backend called by the existing Agent Observatory launchers."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

# Changed 2026-11-10: CLI commands must use the isolated controller selected
# by setup.sh even in a new terminal. Do this before importing host dependencies.
# Shared path detection only; OS-specific behavior stays behind platform factories.
# Changed 2026-11-11 (MAC-026): SUITECTL_NO_CONTROLLER_REEXEC=1 keeps the interpreter the
# caller started. The root test suite sets it (tests/conftest.py): its CLI tests must run on
# the test interpreter, not silently on a production controller venv that happens to exist
# in the checkout under test (their result then differed between a checkout and a worktree).
_controller = Path(__file__).resolve().parent / ".suite-controller" / "bin" / "python"
if (__name__ == "__main__" and _controller.is_file()
        and os.environ.get("SUITECTL_NO_CONTROLLER_REEXEC") != "1"
        and Path(sys.prefix).absolute() != _controller.parent.parent):
    os.execv(str(_controller), [str(_controller), str(Path(__file__).resolve()), *sys.argv[1:]])

from suite_control import SuiteManager, load_config
from suite_control.manager import http_ready

SUITE_ROOT = Path(__file__).resolve().parent


def _add_agents_flags(parser: argparse.ArgumentParser) -> None:
    """The agent-CLI selection flags, identical on ``install`` and ``agents``.

    Agent-CLI installation is ALWAYS opt-in: with neither flag given, nothing is
    installed and nothing is prompted, so a bare ``./install.sh`` and the headless CI
    workflow behave exactly as they did before this step existed.
    """
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--agents", action="append", metavar="SPEC",
                       help="which coding-agent CLIs to install: all | none | ask | "
                            "a comma-separated list (e.g. claude,codex). 'ask' prompts "
                            "only when attached to a real TTY; repeatable")
    group.add_argument("--no-agents", dest="agents", action="store_const", const=["none"],
                       help="explicitly install no agent CLIs (the default)")
    parser.add_argument("--no-link", action="store_true",
                        help="do not symlink an agent CLI that installed outside ~/.local/bin "
                             "into ~/.local/bin (by default one is created when ~/.local/bin is "
                             "already on PATH and nothing is there yet)")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="suitectl", description=__doc__)
    parser.add_argument("--root", type=Path, default=SUITE_ROOT, help=argparse.SUPPRESS)
    parser.add_argument("--config", type=Path, help="machine-local TOML (default: suite.local.toml)")
    parser.add_argument("--observatory-port", type=int)
    parser.add_argument("--ptyd-port", type=int)
    parser.add_argument("--vtt-port", type=int)
    parser.add_argument("--sidecar-port", type=int)
    parser.add_argument("--chatterbox-port", type=int)
    parser.add_argument("--ptyd-pidfile", help=argparse.SUPPRESS)
    parser.add_argument("--ptyd-logfile", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)

    start = commands.add_parser("start", help="start the suite or named services")
    start.add_argument("services", nargs="*")
    start.add_argument("--force", action="store_true", help="stop verified owned process first")
    stop = commands.add_parser("stop", help="stop the suite or named services")
    stop.add_argument("services", nargs="*")
    restart = commands.add_parser("restart", help="restart the suite or named services")
    restart.add_argument("services", nargs="*")
    restart.add_argument("--bring-up", action="store_true",
                         help="after the restart, start every service the suite should be running but "
                              "is not (ptyd; voice while Settings' 'Start voice with the suite' is on). "
                              "Never restarts a healthy service; a failed optional start does not fail "
                              "the restart")
    status = commands.add_parser("status", help="report lifecycle state")
    status.add_argument("services", nargs="*")
    status.add_argument("--json", action="store_true")
    doctor = commands.add_parser("doctor", help="report host capabilities and config provenance")
    doctor.add_argument("--json", action="store_true")
    repair = commands.add_parser("repair", help="clean stale pidfiles, rebuild stale envs, optionally generate launchers")
    repair.add_argument("--desktop-dir", type=Path, help="generate both Linux .desktop files here")
    repair.add_argument("--systemd-dir", type=Path,
                        help="generate this checkout's systemd --user units here "
                             "(e.g. ~/.config/systemd/user)")
    repair.add_argument("--tier", action="append", metavar="TIER", help="scope env rebuild to a tier/component (repeatable)")
    repair.add_argument("--no-rebuild", action="store_true", help="report stale envs but do not rebuild them")
    open_cmd = commands.add_parser("open", help="start if needed, wait at most 30s, open browser")
    open_cmd.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)

    tier_choices = ["core", "voice", "voice-in", "gpu-tts", "lab", "all"]
    install = commands.add_parser("install", help="transactionally install/upgrade component venvs + assets")
    install.add_argument("--tier", action="append", metavar="TIER", choices=tier_choices,
                         help=f"one of {', '.join(tier_choices)} (repeatable; default: everything — core, voice, voice-in, lab, plus gpu-tts when installed or answered yes)")
    install.add_argument("--offline", action="store_true", help="never hit the network; require valid caches")
    install.add_argument("--strict", action="store_true", help="exit non-zero if ANY tier fails (CI)")
    install.add_argument("--no-desktop-app", action="store_true",
                         help="macOS: skip building the native HologramChat.app (it is built by default "
                              "with the core tier; Linux has no such step)")
    install.add_argument("--gpu-voice", choices=("ask", "yes", "no"), default="ask",
                         help="also install the GPU voice (Chatterbox: PyTorch + weights, several GB, "
                              "NVIDIA GPU). ask (default) = a yes/no question in a terminal, no "
                              "elsewhere")
    _add_agents_flags(install)
    agents = commands.add_parser(
        "agents", help="report (and optionally install) the coding-agent CLIs the dashboard spawns")
    agents.add_argument("--json", action="store_true")
    agents.add_argument("--probe", action="store_true",
                        help="also run `<cli> --version` on each CLI that resolves")
    _add_agents_flags(agents)
    agents.add_argument("--dry-run", action="store_true",
                        help="print the install command for each selected CLI, run nothing")
    agents.add_argument("--timeout", type=float, metavar="SECONDS",
                        help="override the per-CLI install timeout")
    update = commands.add_parser(
        "update", help="safe self-update: git fetch + fast-forward, deps re-sync, restart")
    update.add_argument("--tier", action="append", metavar="TIER", choices=tier_choices)
    update.add_argument("--offline", action="store_true")
    update.add_argument("--strict", action="store_true")
    update.add_argument("--desktop-dir", type=Path, help="also refresh launcher .desktop files here")
    verify = commands.add_parser("verify", help="report installed/stale state of each component env")
    verify.add_argument("--tier", action="append", metavar="TIER", choices=tier_choices)
    verify.add_argument("--json", action="store_true")
    uninstall = commands.add_parser("uninstall", help="remove suite-owned files (manifest-driven, scoped)")
    uninstall.add_argument("--program-files", action="store_true", help="remove component venvs + runtime logs/pidfiles")
    uninstall.add_argument("--assets", action="store_true", help="remove downloaded models/voices + caches")
    uninstall.add_argument("--config", action="store_true", help="remove machine-local config files")
    uninstall.add_argument("--user-data", action="store_true", help="(never deletes user data; prints a reminder)")
    uninstall.add_argument("--all", dest="everything", action="store_true", help="program files + assets + config")
    uninstall.add_argument("--dry-run", action="store_true", help="print what would be removed, remove nothing")
    return parser


def _config(args: argparse.Namespace):
    overrides = {
        "observatory_port": args.observatory_port,
        "ptyd_port": args.ptyd_port,
        "vtt_port": args.vtt_port,
        "sidecar_port": args.sidecar_port,
        "chatterbox_port": args.chatterbox_port,
        "ptyd_pidfile": args.ptyd_pidfile,
        "ptyd_logfile": args.ptyd_logfile,
    }
    return load_config(args.root, config_path=args.config, overrides=overrides)


def _bring_up_detached(config) -> None:
    """Run a plain ``start`` in its own session, logging to launcher.log, and return at once: the
    rest of the suite (ptyd, voice — Chatterbox can take minutes to load) comes up without holding
    the restart's caller (a supervisor's deploy step, the UI) for the whole boot."""
    argv = [sys.executable, str(config.root / "suitectl.py")]
    if config.config_path:
        argv += ["--config", str(config.config_path)]
    argv += ["start"]
    with (config.root / "launcher.log").open("ab", buffering=0) as log:
        kwargs = {"cwd": str(config.root), "env": config.service_environment(),
                  "stdin": subprocess.DEVNULL, "stdout": log, "stderr": subprocess.STDOUT}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(argv, **kwargs)
    print("bringing up the rest of the suite in the background (see launcher.log)")


def _want_gpu_voice(choice: str, *, ask=input) -> bool:
    """Whether a default install also takes the GPU voice tier. ``yes``/``no`` decide outright;
    ``ask`` puts a yes/no question to a human at a terminal and says no anywhere else (CI, a
    launcher, a pipe) — a several-GB torch download is never implicit."""
    if choice in ("yes", "no"):
        return choice == "yes"
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty()):
        print("GPU voice (Chatterbox) not installed — non-interactive; add --gpu-voice yes "
              "or run later: python3 suitectl.py install --tier gpu-tts")
        return False
    gpu = shutil.which("nvidia-smi") is not None
    print("Optional: the GPU voice (Chatterbox) — natural cloned voices for HologramChat.")
    print("  PyTorch + model weights, several GB on disk, needs an NVIDIA GPU "
          f"({'NVIDIA GPU found' if gpu else 'no NVIDIA GPU found on this machine'}).")
    answer = str(ask(f"  Install the GPU voice? [{'Y/n' if gpu else 'y/N'}] ")).strip().lower()
    if not answer:
        return gpu
    return answer in ("y", "yes")


def _open(manager: SuiteManager, *, no_browser: bool) -> int:
    config = manager.config
    url = f"http://{config.observatory_host}:{config.observatory_port}"
    health = f"{url}/api/health"
    if not http_ready(health, timeout=2.0):
        # Preserve the launcher's real wall-clock ceiling: starting optional voice
        # services may take longer, so perform the full start in its own detached
        # controller and independently wait no more than 30 seconds for the web UI.
        argv = [sys.executable, str(config.root / "suitectl.py")]
        if config.config_path:
            argv += ["--config", str(config.config_path)]
        argv += ["start"]
        launcher_log = (config.root / "launcher.log").open("ab", buffering=0)
        kwargs = {"cwd": str(config.root), "env": config.service_environment(),
                  "stdin": subprocess.DEVNULL, "stdout": launcher_log,
                  "stderr": subprocess.STDOUT}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(argv, **kwargs)
        launcher_log.close()
        deadline = time.monotonic() + min(30, int(config.browser_timeout))
        while time.monotonic() < deadline and not http_ready(health, timeout=1.0):
            time.sleep(0.25)
    if not http_ready(health, timeout=2.0):
        print(f"ERROR: dashboard failed to answer within {min(30, int(config.browser_timeout))}s; see launcher.log and obs_suite.log", file=sys.stderr)
        return 1
    print(url)
    if not no_browser and os.environ.get("SUITECTL_NO_BROWSER") != "1":
        webbrowser.open(url)
    return 0


def _agents(manager: SuiteManager, args: argparse.Namespace) -> int:
    """``suitectl agents``: report, and install only what the operator asked for.

    With no ``--agents`` it is a pure report — detection never installs. Exit status
    follows the same rule as ``install``: an explicitly NAMED selection is strict (you
    asked for codex, so codex failing is a failure), while ``all``/``ask`` stay
    best-effort over an optional, network-dependent, third-party surface.
    """
    from suite_control.agents import AgentInstaller
    installer = AgentInstaller(manager.config)
    if not args.agents:
        statuses = installer.detect(probe=args.probe)
        if args.json:
            import json as _json
            print(_json.dumps([s.as_dict() for s in statuses], indent=2, sort_keys=True))
        else:
            installer.report(statuses)
            print("install with: suitectl agents --agents all|ask|<name,…>")
        return 0
    result = installer.install(args.agents, dry_run=args.dry_run, timeout=args.timeout,
                               link=not args.no_link)
    if args.json:
        import json as _json
        print(_json.dumps([{"runtime": item.runtime, "ok": item.ok, "action": item.action,
                            "detail": item.detail, "version": item.version,
                            "path": item.path, "log": item.log}
                           for item in result.results], indent=2, sort_keys=True))
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if sys.version_info < (3, 11):
        print("ERROR: suitectl requires Python >= 3.11 (stdlib tomllib)", file=sys.stderr)
        return 2
    try:
        manager = SuiteManager(_config(args))
        if args.command == "start":
            return 0 if manager.start(args.services, force=args.force) else 1
        if args.command == "stop":
            return 0 if manager.stop(args.services) else 1
        if args.command == "restart":
            ok = manager.restart(args.services)
            if ok and args.bring_up:
                _bring_up_detached(manager.config)
            return 0 if ok else 1
        if args.command == "status":
            manager.status(args.services, json_output=args.json)
            return 0
        if args.command == "doctor":
            report = manager.doctor(json_output=args.json)
            # A refused host flavour (WSL1 — see suite_control/platform/linux/wsl.py) is
            # a failed doctor, not a footnote: the refusal must be visible to whatever
            # script called us, never degraded silently into a green report.
            flavor = report.get("host_flavor") or {}
            if flavor.get("refused"):  # type: ignore[union-attr]
                return 1
            return 0 if report["python"]["ok"] else 1  # type: ignore[index]
        if args.command == "repair":
            manager.repair(desktop_dir=args.desktop_dir, systemd_dir=args.systemd_dir)
            from suite_control.install import Installer
            actions = Installer(manager.config, manager=manager).repair(
                args.tier, rebuild=not args.no_rebuild)
            return 0 if all(item.ok for item in actions) or args.no_rebuild else 1
        if args.command == "open":
            return _open(manager, no_browser=args.no_browser)
        if args.command == "agents":
            return _agents(manager, args)
        if args.command == "install":
            from suite_control.install import Installer
            installer = Installer(manager.config, manager=manager)
            if args.tier and args.gpu_voice != "ask":
                print("note: --gpu-voice is ignored with --tier (name gpu-tts as a tier instead)")
            with_gpu = (not args.tier and not manager.config.gpu_tts
                        and not getattr(installer, "gpu_tts_installed", lambda: False)()   # installed: kept in sync, no question
                        and _want_gpu_voice(args.gpu_voice))
            extra = {"with_gpu_tts": True} if with_gpu else {}
            if args.no_desktop_app:
                extra["with_desktop"] = False
            result = installer.install(args.tier, offline=args.offline, strict=args.strict, **extra)
            # Agent CLIs are OPTIONAL and EXTERNAL: they run after the tiers, they are
            # never implicit (only with an explicit --agents), and their outcome never
            # touches this command's exit code — a vendor being down must not turn a
            # good suite install into a failed one.
            if args.agents:
                from suite_control.agents import AgentInstaller
                AgentInstaller(manager.config).install(args.agents, link=not args.no_link)
            if args.strict:
                return 0 if result.ok else 1
            return 0 if result.core_ok else 1
        if args.command == "update":
            from suite_control.selfupdate import inside_ptyd_pane, run_update
            if inside_ptyd_pane():
                print("REFUSED: this terminal is an observatory pane. The update restarts ptyd, "
                      "which would close this pane and kill the update before the suite is "
                      "started again. Run it from a terminal outside the observatory, or press "
                      "Update now on the dashboard.", file=sys.stderr)
                return 3
            outcome = run_update(
                manager.config, manager=manager, tiers=args.tier, offline=args.offline,
                strict=args.strict, desktop_dir=args.desktop_dir)
            if outcome.refused:
                print(f"REFUSED: {outcome.reason}", file=sys.stderr)
                return 3
            return 0 if outcome.ok else 1
        if args.command == "verify":
            from suite_control.install import Installer
            report = Installer(manager.config, manager=manager).verify(args.tier)
            if args.json:
                import json as _json
                print(_json.dumps(report, indent=2, sort_keys=True))
            else:
                for item in report:
                    tag = "ok" if item["ok"] else ("not-installed" if not item["installed"] else "STALE")
                    reasons = f" — {'; '.join(item['reasons'])}" if item["reasons"] else ""
                    print(f"{item['component']:<12} [{item['tier']}] {tag}{reasons}")
            # An explicit `--tier` request must verify EXACTLY what was asked: every
            # selected component (optional included) has to be ok. Only the default
            # (no --tier) treats optional tiers as best-effort and gates on core.
            gated = report if args.tier else [item for item in report if not item["optional"]]
            return 0 if all(item["ok"] for item in gated) else 1
        if args.command == "uninstall":
            from suite_control.install import Installer
            removed = Installer(manager.config, manager=manager).uninstall(
                program_files=args.program_files, assets=args.assets, config=args.config,
                user_data=args.user_data, everything=args.everything, dry_run=args.dry_run)
            for line in removed:
                print(line)
            return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

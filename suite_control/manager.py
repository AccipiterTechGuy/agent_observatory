"""Shared lifecycle logic used by every platform backend."""

from __future__ import annotations

import json
import http.client
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Iterable

import psutil

from .config import SuiteConfig
from .platform import make_process_backend
from .process import (ListenerProbeError, ProcessIdentity, identity_matches,
                      listener_processes, process_looks_owned)
from .services import (LEGACY_CHATTERBOX_VENV, ServiceSpec, chatterbox_launch_env,
                       chatterbox_venv, enabled_order, normalize_service,
                       service_specs, venv_python, vtt_launch_env)


def http_ready(url: str, timeout: float = 1.0) -> bool:
    """Probe a service health URL directly, without proxy or environment lookup."""
    try:
        target = urllib.parse.urlsplit(url)
        if target.scheme not in {"http", "https"} or not target.hostname:
            return False
        connection_type = (http.client.HTTPSConnection
                           if target.scheme == "https" else http.client.HTTPConnection)
        connection = connection_type(target.hostname, target.port, timeout=timeout)
        try:
            path = urllib.parse.urlunsplit(("", "", target.path or "/", target.query, ""))
            connection.request("GET", path, headers={"Connection": "close"})
            response = connection.getresponse()
            return 200 <= response.status < 400
        finally:
            connection.close()
    except (OSError, http.client.HTTPException, ValueError):
        return False


class SuiteManager:
    def __init__(self, config: SuiteConfig, *, output=print):
        self.config = config
        self.specs = service_specs(config)
        self.backend = make_process_backend()
        self.output = output

    def select(self, names: Iterable[str] | None = None, *, reverse: bool = False,
               all_services: bool = False) -> list[ServiceSpec]:
        selected = [normalize_service(name) for name in (names or [])]
        if not selected or selected == ["suite"] or selected == ["all"]:
            selected = (["ptyd", "observatory", "vtt", "sidecar", "chatterbox"]
                        if all_services else enabled_order(self.config))
        unknown = [name for name in selected if name not in self.specs]
        if unknown:
            raise ValueError(f"unknown service(s): {', '.join(unknown)}")
        result = [self.specs[name] for name in selected]
        return list(reversed(result)) if reverse else result

    def _identity_process(self, spec: ServiceSpec) -> psutil.Process | None:
        identity = ProcessIdentity.read(spec.pidfile)
        if identity is None or identity.port != spec.port:
            return None
        process = identity_matches(identity, spec.name, spec.cwd)
        if process is None or not process_looks_owned(process, spec.cwd, spec.markers):
            return None
        return process

    def _owned_listener(self, spec: ServiceSpec,
                        listeners: list[psutil.Process] | None = None) -> psutil.Process | None:
        for process in listener_processes(spec.port) if listeners is None else listeners:
            if process_looks_owned(process, spec.cwd, spec.markers):
                return process
        return None

    @staticmethod
    def _support(spec: ServiceSpec) -> str:
        if not spec.supported:
            return f"unsupported:{spec.unsupported_reason}"
        return "supported" if platform.system().lower() == "linux" else "expected-ok-untested"

    def state(self, spec: ServiceSpec) -> dict[str, object]:
        if not spec.supported:
            return {"state": "unsupported", "healthy": False, "owned": False,
                    "reason": spec.unsupported_reason, "pid": None}
        process = self._identity_process(spec)
        healthy = http_ready(spec.url)
        if healthy:
            try:
                owned_listener = self._owned_listener(spec)
            except ListenerProbeError as exc:
                return {
                    "state": "running", "healthy": True, "owned": bool(process),
                    "pid": process.pid if process else None,
                    "reason": f"healthy; listener ownership unknown: {exc}",
                }
            return {"state": "running", "healthy": True,
                    "owned": bool(process or owned_listener),
                    "pid": (process or owned_listener).pid if (process or owned_listener) else None,
                    "reason": "healthy" if (process or owned_listener) else "foreign/unverified listener"}
        if process and process.is_running():
            return {"state": "starting", "healthy": False, "owned": True,
                    "pid": process.pid, "reason": "process alive; health not ready"}
        try:
            listeners = listener_processes(spec.port)
            owned_listener = self._owned_listener(spec, listeners)
        except ListenerProbeError as exc:
            free = port_available(spec.host, spec.port)
            return {
                "state": "unknown", "healthy": False, "owned": False,
                "pid": None, "port_available": free,
                "reason": f"listener ownership unknown: {exc}; "
                           f"independent bind check says {'free' if free else 'occupied'}",
            }
        if listeners:
            pids = ",".join(str(item.pid) for item in listeners)
            return {"state": "collision", "healthy": False, "owned": bool(owned_listener),
                    "pid": owned_listener.pid if owned_listener else None,
                    "reason": f"port {spec.port} listened by pid(s) {pids}"}
        return {"state": "stopped", "healthy": False, "owned": False,
                "pid": None, "reason": "not running"}

    def start(self, names: Iterable[str] | None = None, *, force: bool = False) -> bool:
        ok = True
        core_failed = False
        for spec in self.select(names):
            if core_failed:
                self.output(f"ERROR: skipping {spec.name}: required core dependency failed")
                continue
            setup_only = (
                spec.name == "sidecar"
                and self.config.service_environment().get("VOICE_SIDECAR_SETUP_ONLY", "0") == "1"
            )
            if setup_only:
                try:
                    if spec.prepare is None:
                        raise RuntimeError("sidecar has no bootstrap hook")
                    spec.prepare()
                    self.output("sidecar dependencies and Kokoro voice assets are ready (setup only)")
                except Exception as exc:
                    self.output(f"ERROR: sidecar setup failed: {exc}")
                    ok = False
                continue
            if force:
                if not self.stop([spec.name]):
                    self.output(f"ERROR: refusing forced start of {spec.name}: existing process is not owned")
                    ok = False
                    core_failed = spec.tier == "core" and not spec.optional
                    continue
            state = self.state(spec)
            if state["healthy"]:
                self.output(f"{spec.name} already running on :{spec.port} (healthy)")
                continue
            if state["state"] == "starting":
                # our own process is still booting (Chatterbox loads its model before it binds):
                # a second launch would load it twice and fight over the pidfile
                self.output(f"{spec.name} is still starting on :{spec.port} — not launching another")
                if not spec.optional:
                    ok = False                       # a core service that is not up yet is not "started"
                continue
            if state["state"] == "unknown":
                # A bind success is enough to prove that this start will not
                # take over an occupied port, but the ownership probe itself
                # remains visibly unknown in status/doctor output.
                if state.get("port_available") is not True:
                    self.output(f"ERROR: {spec.name} cannot start: {state['reason']}")
                    ok = False
                    core_failed = spec.tier == "core" and not spec.optional
                    continue
            if not spec.supported:
                message = f"{spec.name} unsupported: {spec.unsupported_reason}"
                self.output(("WARN: " if spec.optional or spec.name == "ptyd" and os.name == "nt" else "ERROR: ") + message)
                if not spec.optional and not (spec.name == "ptyd" and os.name == "nt"):
                    ok = False
                    core_failed = spec.tier == "core"
                continue
            if state["state"] == "collision":
                self.output(f"{'WARN' if spec.optional else 'ERROR'}: {spec.name} cannot start: {state['reason']}")
                ok = ok and spec.optional
                core_failed = core_failed or (spec.tier == "core" and not spec.optional)
                continue
            if not spec.argv:
                self.output(f"WARN: {spec.name} command unavailable")
                ok = ok and spec.optional
                core_failed = core_failed or (spec.tier == "core" and not spec.optional)
                continue
            try:
                if spec.verify:
                    # Runtime launch verifies the env; it never installs or downloads
                    # (ledger #12/#14). Missing deps route the operator to the installer.
                    spec.verify()
                spec.logfile.parent.mkdir(parents=True, exist_ok=True)
                env = self.config.service_environment()
                if spec.name == "vtt":
                    env = vtt_launch_env(self.config, env)
                if spec.name == "chatterbox":
                    env = chatterbox_launch_env(self.config, env)
                with spec.logfile.open("ab", buffering=0) as log:
                    process = self.backend.popen(
                        spec.argv, cwd=str(spec.cwd), env=env, stdin=subprocess.DEVNULL,
                        stdout=log, stderr=subprocess.STDOUT,
                    )
                ps_process = psutil.Process(process.pid)
                identity = ProcessIdentity.from_process(spec.name, ps_process, spec.port)
                identity.write(spec.pidfile)
            except Exception as exc:
                self.output(f"{'WARN' if spec.optional else 'ERROR'}: {spec.name} failed to launch: {exc}")
                spec.pidfile.unlink(missing_ok=True)
                ok = ok and spec.optional
                core_failed = core_failed or (spec.tier == "core" and not spec.optional)
                continue

            if spec.settle_seconds:
                time.sleep(spec.settle_seconds)
            deadline = time.monotonic() + max(0.0, spec.readiness_timeout - spec.settle_seconds)
            while time.monotonic() < deadline and process.poll() is None:
                if http_ready(spec.url):
                    break
                time.sleep(0.2)
            if http_ready(spec.url):
                self.output(f"{spec.name} started (pid {process.pid}) on {spec.host}:{spec.port} — log: {spec.logfile.name}")
            else:
                reason = "exited during startup" if process.poll() is not None else "health timeout"
                self.output(f"{'WARN' if spec.optional else 'ERROR'}: {spec.name} {reason}; see {spec.logfile}")
                owned = self._identity_process(spec)
                if owned is not None:
                    self.backend.terminate(owned, group_owned=True)
                spec.pidfile.unlink(missing_ok=True)
                ok = ok and spec.optional
                core_failed = core_failed or (spec.tier == "core" and not spec.optional)
        return ok

    def stop(self, names: Iterable[str] | None = None) -> bool:
        ok = True
        explicit = list(names or [])
        for spec in self.select(explicit, reverse=not bool(explicit), all_services=not bool(explicit)):
            process = self._identity_process(spec)
            group_owned = process is not None
            if process is None:
                try:
                    process = self._owned_listener(spec)
                except ListenerProbeError as exc:
                    if not port_available(spec.host, spec.port):
                        self.output(f"UNKNOWN: {spec.name} cannot inspect :{spec.port}: {exc}")
                        ok = False
                        continue
                    # A successful bind proves there is no listener to stop,
                    # while the psutil ownership capability remains unknown.
                    process = None
            if process is not None:
                try:
                    self.backend.terminate(process, group_owned=group_owned)
                    self.output(f"stopped {spec.name} (pid {process.pid})")
                except Exception as exc:
                    self.output(f"ERROR: failed to stop {spec.name}: {exc}")
                    ok = False
            else:
                try:
                    listeners = listener_processes(spec.port)
                except ListenerProbeError as exc:
                    if not port_available(spec.host, spec.port):
                        self.output(f"UNKNOWN: {spec.name} cannot inspect :{spec.port}: {exc}")
                        ok = False
                        continue
                    listeners = []
                if listeners:
                    self.output(f"REFUSED: {spec.name} port :{spec.port} belongs to an unverified process")
                    ok = False
            spec.pidfile.unlink(missing_ok=True)
            time.sleep(0.05)
            try:
                remaining = listener_processes(spec.port)
            except ListenerProbeError as exc:
                if port_available(spec.host, spec.port):
                    remaining = []
                else:
                    self.output(f"UNKNOWN: {spec.name} cannot verify :{spec.port} after stop: {exc}")
                    ok = False
                    continue
            if remaining:
                self.output(
                    f"REFUSED: {spec.name} port :{spec.port} remains owned by unverified "
                    f"pid(s) {','.join(str(item.pid) for item in remaining)}"
                )
                ok = False
        return ok

    def restart(self, names: Iterable[str] | None = None) -> bool:
        chosen = list(names or [])
        return self.stop(chosen) and self.start(chosen)

    def status(self, names: Iterable[str] | None = None, *, json_output: bool = False) -> list[dict[str, object]]:
        report: list[dict[str, object]] = []
        explicit = list(names or [])
        for spec in self.select(explicit, all_services=not bool(explicit)):
            item = {"service": spec.name, "tier": spec.tier, "port": spec.port,
                    "support": self._support(spec), **self.state(spec)}
            report.append(item)
        if json_output:
            self.output(json.dumps(report, indent=2, sort_keys=True))
        else:
            for item in report:
                pid = f" pid={item['pid']}" if item["pid"] else ""
                self.output(
                    f"{item['service']:<12} {item['state']:<11} :{item['port']}{pid} "
                    f"[{item['support']}] — {item['reason']}"
                )
        return report

    def repair(self, *, desktop_dir: Path | None = None,
               systemd_dir: Path | None = None) -> list[str]:
        actions: list[str] = []
        for spec in self.specs.values():
            if not spec.pidfile.exists():
                continue
            if self._identity_process(spec) is None:
                listener = self._owned_listener(spec)
                if listener is not None:
                    ProcessIdentity.from_process(spec.name, listener, spec.port).write(spec.pidfile)
                    actions.append(f"adopted verified {spec.name} listener pid {listener.pid}")
                    continue
                spec.pidfile.unlink(missing_ok=True)
                actions.append(f"removed stale/unverified {spec.pidfile.name}")
        if not actions:
            actions.append("no stale pidfiles found")
        if desktop_dir is not None:
            from .platform import make_desktop_integration
            integration = make_desktop_integration()
            if not integration.supported:
                actions.append(f"no desktop integration on this OS ({integration.name})")
            else:
                generated = integration.generate_entries(self.config.root, desktop_dir)
                actions.extend(f"generated {path}" for path in generated)
                from .manifest import Manifest
                manifest = Manifest.load(self.config.root)
                manifest.record_desktop_dir(str(Path(desktop_dir).expanduser().resolve()))
                manifest.save(now=time.strftime("%Y-%m-%dT%H:%M:%S%z") or "unknown")
        if systemd_dir is not None:
            from .platform import make_desktop_integration
            integration = make_desktop_integration()
            generated = integration.generate_service_units(self.config.root, systemd_dir)
            if not generated:
                actions.append(f"no service units for this OS ({integration.name})")
            else:
                actions.extend(f"generated {path}" for path in generated)
                actions.append("run: systemctl --user daemon-reload")
        for action in actions:
            self.output(action)
        return actions

    def doctor(self, *, json_output: bool = False) -> dict[str, object]:
        capabilities = []
        for spec in self.specs.values():
            capabilities.append({"service": spec.name, "tier": spec.tier,
                                 "support": self._support(spec),
                                 "state": self.state(spec)["state"]})

        cbx_venv = chatterbox_venv(self.config)
        tts_dir = self.config.root / "agent_observatory" / "head_animator" / "tts"
        venvs = {}
        for name, (venv_dir, requirements) in {
            "observatory": (self.config.root / "agent_observatory" / ".venv",
                            self.config.root / "agent_observatory" / "requirements.txt"),
            "ptyd": (self.config.root / "pty_terminal" / ".venv",
                     self.config.root / "pty_terminal" / "requirements.txt"),
            "voice": (self.config.root / "agent_observatory" / "voice" / ".venv",
                      self.config.root / "agent_observatory" / "voice" / "requirements.txt"),
            "vtt": (self.config.root / "video_transformation_to_text" / ".venv",
                    self.config.root / "video_transformation_to_text" / "requirements.txt"),
            "chatterbox": (cbx_venv, tts_dir / "requirements.txt"),
        }.items():
            python = venv_python(venv_dir)
            if not python.is_file():
                state = "missing"
            elif (requirements.is_file()
                  and (venv_dir / "pyvenv.cfg").is_file()
                  and requirements.stat().st_mtime > (venv_dir / "pyvenv.cfg").stat().st_mtime):
                state = "stale:requirements newer than interpreter"
            else:
                state = "ready"
            venvs[name] = {"path": str(python), "state": state}
        # The pre-P3 chatterbox env: reported honestly, never deleted (operator data).
        if (LEGACY_CHATTERBOX_VENV.exists()
                and LEGACY_CHATTERBOX_VENV.resolve() != cbx_venv.resolve()
                and venv_python(cbx_venv).is_file()):
            venvs["chatterbox-legacy"] = {
                "path": str(LEGACY_CHATTERBOX_VENV),
                "state": "orphaned-legacy (superseded by the repo venv; remove by hand when ready)",
            }

        ports = {}
        for spec in self.specs.values():
            try:
                listeners = listener_processes(spec.port)
                owned = self._owned_listener(spec, listeners)
                ports[spec.name] = {
                    "port": spec.port, "collision": bool(listeners and not owned),
                    "pids": [process.pid for process in listeners],
                }
            except ListenerProbeError as exc:
                ports[spec.name] = {
                    "port": spec.port, "state": "unknown", "collision": None,
                    "pids": [], "reason": str(exc),
                }
        search_path = self.config.service_environment().get("PATH")
        # ONE detection for the agent CLIs, shared with `suitectl agents` and the
        # install step (suite_control/agents.py) rather than a second hand-rolled
        # list here. It covers every CREW_RUNTIMES key — the old seven missed `kimi`
        # and the in-repo `local` harness — and it distinguishes "installed but not on
        # PATH" from "missing", which a bare which() cannot: three of the vendors
        # install outside ~/.local/bin. `clis` keeps its historical shape (command ->
        # path or "missing"); `agent_clis` carries the detail.
        from .agents import AgentInstaller
        agent_status = AgentInstaller(self.config, output=lambda *_: None).detect()
        clis = {status.command: (status.path if status.present else "missing")
                for status in agent_status}
        agent_clis = [status.as_dict() for status in agent_status]
        gpu = "none"
        try:
            probe = subprocess.run(
                [sys.executable, "-c", "import torch; print('cuda' if torch.cuda.is_available() else ('mps' if getattr(torch.backends,'mps',None) and torch.backends.mps.is_available() else 'none'))"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            if probe.stdout.strip() in {"cuda", "mps", "none"}:
                gpu = probe.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        espeak = shutil.which("espeak-ng", path=search_path) or shutil.which("espeak", path=search_path) or "missing"
        report: dict[str, object] = {
            "platform": {"system": platform.system(), "release": platform.release(),
                         "backend": self.backend.name},
            "python": {"version": platform.python_version(), "floor": "3.11",
                       "ok": sys.version_info >= (3, 11),
                       "tier_floors": {"core": "3.11", "voice": "3.11",
                                         "voice-in": "3.11", "gpu-tts": "3.11"}},
            "capabilities": capabilities, "clis": clis, "agent_clis": agent_clis,
            "ports": ports, "venvs": venvs,
            "gpu": gpu, "espeak": espeak,
            "config": {key: {"value": value, "source": self.config.provenance[key]}
                       for key, value in self.config.values.items()},
        }
        # Host sub-flavour (today: WSL). Absent on a plain host — the key is omitted
        # rather than set to null so `doctor` and `doctor --json` on plain Linux stay
        # byte-identical to their pre-W1 output (tests/test_doctor_wsl.py proves it).
        from .platform import detect_host_flavor
        flavor = detect_host_flavor(self.config.root)
        if flavor is not None:
            report["host_flavor"] = flavor.as_dict()
        # Codex's shared background service (added 2026-11-11). Like host_flavor, the key exists
        # only when there is something to report, so a healthy host's output is unchanged.
        from .codex_service import service_report
        codex_path = next((st.path for st in agent_status if st.command == "codex" and st.present), "")
        codex_service = service_report(codex_path)
        if codex_service is not None:
            report["codex_service"] = codex_service
        if json_output:
            self.output(json.dumps(report, indent=2, sort_keys=True))
            return report
        py = report["python"]
        self.output(f"platform: {platform.system()} {platform.release()} ({self.backend.name})")
        if flavor is not None:
            self.output(f"host: {flavor.label}")
            if flavor.refused:
                self.output(flavor.refusal)
                self.output(flavor.fix)
            for warning in flavor.warnings:
                self.output(warning)
        self.output(f"python: {platform.python_version()} floor={py['floor']} ok={str(py['ok']).lower()}")  # type: ignore[index]
        self.output("capabilities:")
        for item in capabilities:
            self.output(f"  {item['service']:<12} {item['support']} state={item['state']}")
        self.output("resolved CLIs:")
        from .agents import format_report
        for line in format_report(agent_status):
            self.output(line)
        recorded = [s for s in agent_status if s.recorded.get("method")]
        if recorded:
            self.output("agent CLIs this host installed (suitectl agents):")
            for status in recorded:
                entry = status.recorded
                self.output(f"  {status.runtime:<12} {entry.get('version') or 'version unknown'} "
                            f"via {entry.get('method')} at {entry.get('installed_at')}")
        if codex_service is not None:
            self.output(f"codex service: {codex_service['status']} "
                        f"(cli {codex_service['cli_version'] or '?'}, "
                        f"service {codex_service['service_version'] or '?'})")
            for warning in codex_service["warnings"]:
                self.output(f"  WARN {warning}")
        self.output(f"gpu: {gpu}")
        self.output(f"espeak: {espeak}")
        self.output("ports:")
        for name, item in ports.items():
            if item.get("state") == "unknown":
                state = f"UNKNOWN ({item['reason']})"
            else:
                state = "COLLISION" if item["collision"] else (f"listening pid={item['pids']}" if item["pids"] else "free")
            self.output(f"  {name:<12} :{item['port']} {state}")
        self.output("venvs:")
        for name, item in venvs.items():
            self.output(f"  {name:<12} {item['state']} ({item['path']})")
        self.output("config provenance:")
        for key in sorted(self.config.values):
            self.output(f"  {key:<22} {self.config.values[key]!r} [{self.config.provenance[key]}]")
        if flavor is not None:
            self.output(flavor.section_title)
            for row in flavor.capabilities:
                note = f"   ({row.note})" if row.note else ""
                self.output(f"  {row.capability:<22} {row.status}{note}")
        return report


def port_available(host: str, port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False

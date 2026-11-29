"""Service declarations for the existing Agent Observatory launcher stack."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import SuiteConfig
from .platform import current_os


PTYD_WINDOWS_HOLD_REASON = (
    "native Windows ConPTY is present but unverified; hold pending a hosted "
    "Windows acceptance lane; WSL2 is the supported Windows path"
)


def _runtime_path(config: SuiteConfig, key: str) -> Path:
    """Resolve a pidfile/logfile config value relative to the suite root."""
    value = Path(getattr(config, key))
    return value if value.is_absolute() else config.root / value


def venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


# The pre-P3 chatterbox env location. Never written to anymore and never deleted
# (operator data) — doctor reports it as orphaned-legacy once the repo venv exists.
LEGACY_CHATTERBOX_VENV = Path.home() / ".venvs" / "chatterbox-tts"


def chatterbox_venv(config: SuiteConfig) -> Path:
    """The chatterbox venv — repo-contained by default (ledger #15), env-overridable.

    Single source of truth shared by the launcher (service_specs), the installer
    (component_table) and doctor, so they can never disagree on where the env lives.
    """
    default = config.root / "agent_observatory" / "head_animator" / "tts" / ".venv"
    return Path(config.service_environment().get("CHATTERBOX_VENV", str(default)))


def vtt_launch_env(config: SuiteConfig, env: dict[str, str] | None = None) -> dict[str, str]:
    """The EXACT environment the vtt service is spawned with: the resolved service environment
    (including operator overrides such as ``CUDA_VISIBLE_DEVICES``) plus VTT's own additions.
    SuiteManager.start launches with it, and the speech-to-text readiness probe runs under it,
    so the probe can never measure a different device/import policy than the service."""
    env = dict(config.service_environment() if env is None else env)
    env["PYTHONPATH"] = str(config.root / "video_transformation_to_text")
    env.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    return env


def chatterbox_launch_env(config: SuiteConfig, env: dict[str, str], *,
                          system: str | None = None) -> dict[str, str]:
    """Spawn-env for the chatterbox service (P3 offline/device rules) — FORCED, not defaulted.

    The card's contract is unconditional: the runtime reads the repo cache the
    installer warms and it does NOT download. ``service_environment`` only
    ``setdefault``s the HF vars, so an ordinary inherited environment (a pane that
    inherited another checkout's ``HF_HOME``, or a shell exporting
    ``HF_HUB_OFFLINE=0``) could silently point the runtime at a foreign cache and
    re-enable the network (auditor finding 1, rework #1). This seam therefore FORCES
    ``HF_HOME``/``HF_HUB_CACHE`` to the repo cache and the offline flags to ``1`` in
    the SPAWNED process env — before torch/transformers are imported.

    ``CHATTERBOX_ONLINE=1`` is the ONLY escape hatch, and it lifts exactly the two
    offline flags (downloads re-enabled, into the same repo cache — the cache layout
    is a contract, not a preference). On macOS, ``PYTORCH_ENABLE_MPS_FALLBACK=1`` is
    exported so mps runs fall back to CPU on unsupported ops instead of crashing.
    """
    env = dict(env)
    env.setdefault("CHATTERBOX_PRELOAD", "original,turbo")
    env["HF_HOME"] = str(config.hf_cache)
    env["HF_HUB_CACHE"] = str(config.hf_cache / "hub")
    if env.get("CHATTERBOX_ONLINE", "").strip().lower() in {"1", "true", "yes", "on"}:
        env.pop("HF_HUB_OFFLINE", None)
        env.pop("TRANSFORMERS_OFFLINE", None)
    else:
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
    if (system or platform.system()) == "Darwin":
        env.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    return env


@dataclass(slots=True)
class ServiceSpec:
    name: str
    tier: str
    cwd: Path
    argv: list[str]
    host: str
    port: int
    health_path: str
    pidfile: Path
    logfile: Path
    optional: bool = False
    supported: bool = True
    unsupported_reason: str = ""
    settle_seconds: float = 0.0
    readiness_timeout: float = 10.0
    markers: tuple[str, ...] = field(default_factory=tuple)
    prepare: Callable[[], None] | None = None
    verify: Callable[[], None] | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}{self.health_path}"


def _verify_hook(venv: Path, imports: tuple[str, ...], tier: str, service: str,
                 env: Callable[[], dict[str, str]] | None = None) -> Callable[[], None]:
    """Runtime-only env check — NEVER installs (ledger #12/#14).

    Normal startup verifies the env exists and imports; missing deps are an
    installer error, not a silent pip/download during launch. ``env`` gives the check the
    SAME environment the service will run with: importing chatterbox pulls in diffusers,
    which writes a cache marker into ``HF_HUB_CACHE`` — under an inherited environment that
    was another checkout's cache (seen in the 2026-10-30 isolated install trial).
    """

    def verify() -> None:
        python = venv_python(venv)
        if not python.is_file():
            raise RuntimeError(
                f"{service} environment is not installed at {venv}; "
                f"run: python suitectl.py install --tier {tier}"
            )
        check = subprocess.run(
            [str(python), "-c", "import " + ",".join(imports)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            env=env() if env else None,
        )
        if check.returncode:
            raise RuntimeError(
                f"{service} environment is incomplete; "
                f"run: python suitectl.py repair --tier {tier}"
            )

    return verify


def _build_hook(config: SuiteConfig, key: str) -> Callable[[], None]:
    """Install-time build for the VOICE_SIDECAR_SETUP_ONLY setup path.

    Delegates to the transactional installer so there is exactly one build code
    path; the runtime launch never reaches this hook.
    """

    def build() -> None:
        import time as _time

        from .install import Installer

        installer = Installer(config, output=lambda *_: None)
        result = installer.install_component(
            installer.components[key], offline=False,
            now=_time.strftime("%Y-%m-%dT%H:%M:%S%z") or "unknown",
        )
        if not result.ok:
            raise RuntimeError(f"{key} setup failed: {result.detail}")

    return build


def _vtt_spec(config: SuiteConfig) -> tuple[list[str], dict[str, str]]:
    root = config.root
    directory = root / "video_transformation_to_text"
    nemo = venv_python(directory / ".venv_nemo")
    plain = venv_python(directory / ".venv")
    env: dict[str, str] = {"PYTHONPATH": str(directory),
                           "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True"}
    if nemo.is_file():
        configured_model = config.vtt_nemotron_dir
        if configured_model:
            env["VTT_NEMOTRON_DIR"] = configured_model
        return [str(nemo), "-m", "vtt.server", "--host", config.vtt_host,
                "--port", str(config.vtt_port)], env
    if plain.is_file():
        return [str(plain), "-m", "vtt.server", "--host", config.vtt_host,
                "--port", str(config.vtt_port)], env
    return [], env


def service_specs(config: SuiteConfig) -> dict[str, ServiceSpec]:
    root = config.root
    env = config.service_environment()
    pty_dir = root / "pty_terminal"
    obs_dir = root / "agent_observatory"
    voice_dir = obs_dir / "voice"
    tts_dir = obs_dir / "head_animator" / "tts"
    vtt_argv, _ = _vtt_spec(config)
    voice_python = venv_python(voice_dir / ".venv")
    cbx_venv = chatterbox_venv(config)
    chatterbox_python = venv_python(cbx_venv)
    chatterbox_argv = [str(chatterbox_python), str(tts_dir / "server.py")]
    ptyd_supported = current_os() != "windows"

    specs = {
        "ptyd": ServiceSpec(
            "ptyd", "core", pty_dir,
            [str(venv_python(pty_dir / ".venv")), "-m", "ptyd.daemon"],
            config.ptyd_host, config.ptyd_port, "/health",
            _runtime_path(config, "ptyd_pidfile"),
            _runtime_path(config, "ptyd_logfile"),
            # Native Windows ConPTY remains held until a hosted acceptance lane
            # passes; Linux/macOS use the POSIX backend and WSL2 is supported.
            supported=ptyd_supported,
            unsupported_reason="" if ptyd_supported else PTYD_WINDOWS_HOLD_REASON,
            settle_seconds=0.7, readiness_timeout=10.0, markers=("ptyd.daemon",),
            # Same guard observatory already carries, and the reason ptyd resolves its
            # interpreter with venv_python() rather than falling back to the host one: without
            # both, a failed core install let ptyd launch under the HOST python and report a bare
            # "ModuleNotFoundError: No module named 'fastapi'" in the ptyd log — the true cause
            # being that the tier never installed at all.
            # Import list deliberately MATCHES the installer's ptyd smoke test
            # (suite_control/install.py component_table) — if the two drift, a dep can leave
            # pty_terminal/requirements.txt and produce an install-passes/launch-fails split.
            verify=_verify_hook(pty_dir / ".venv",
                                ("fastapi", "uvicorn", "psutil", "pyte"),
                                "core", "ptyd"),
        ),
        "observatory": ServiceSpec(
            "observatory", "core", obs_dir,
            [str(venv_python(obs_dir / ".venv")), "-m", "uvicorn", "app:app",
             "--host", config.observatory_host, "--port", str(config.observatory_port),
             "--no-access-log"],
            config.observatory_host, config.observatory_port, "/api/health",
            _runtime_path(config, "obs_pidfile"),
            _runtime_path(config, "obs_logfile"),
            settle_seconds=3.0,
            readiness_timeout=30.0, markers=("uvicorn", "app:app"),
            verify=_verify_hook(obs_dir / ".venv",
                                ("fastapi", "uvicorn", "jinja2", "yaml", "httpx",
                                 "websockets", "PIL", "psutil"), "core", "observatory"),
            prepare=_build_hook(config, "observatory"),
        ),
        "vtt": ServiceSpec(
            "vtt", "voice-in", root / "video_transformation_to_text", vtt_argv,
            config.vtt_host, config.vtt_port, "/health",
            _runtime_path(config, "vtt_pidfile"),
            _runtime_path(config, "vtt_logfile"),
            optional=True, supported=bool(vtt_argv),
            unsupported_reason=("VTT venv missing (.venv_nemo or .venv); run: python suitectl.py "
                                "install --tier voice-in" if not vtt_argv else ""),
            settle_seconds=2.0, readiness_timeout=10.0, markers=("vtt.server",),
        ),
        "sidecar": ServiceSpec(
            "sidecar", "voice", voice_dir,
            [str(voice_python), "-m", "uvicorn", "stt_sidecar:app",
             "--host", config.sidecar_host, "--port", str(config.sidecar_port)],
            config.sidecar_host, config.sidecar_port, "/health",
            _runtime_path(config, "sidecar_pidfile"),
            _runtime_path(config, "sidecar_logfile"),
            # A missing voice venv used to show as "stopped [supported]", which hid why the
            # HoloChat mic buttons stayed greyed out; name the install step like vtt/chatterbox.
            optional=True, supported=voice_python.is_file(),
            unsupported_reason=(f"no venv at {voice_dir / '.venv'}; run: python suitectl.py "
                                "install --tier voice" if not voice_python.is_file() else ""),
            settle_seconds=2.0,
            readiness_timeout=10.0, markers=("uvicorn", "stt_sidecar:app"),
            verify=_verify_hook(voice_dir / ".venv",
                                # kokoro_onnx is the guaranteed voice since TTS-2 — must mirror the
                                # voice Component's import tuple in install.py.
                                ("fastapi", "uvicorn", "multipart", "kokoro_onnx"), "voice", "sidecar"),
            prepare=_build_hook(config, "voice"),
        ),
        "chatterbox": ServiceSpec(
            "chatterbox", "gpu-tts", tts_dir, chatterbox_argv,
            config.chatterbox_host, config.chatterbox_port, "/health",
            tts_dir / ".run" / "server.pid",
            Path(env.get("CHATTERBOX_LOG", str(tts_dir / ".run" / "server.log"))), optional=True,
            supported=chatterbox_python.is_file(),
            unsupported_reason=(f"no venv at {cbx_venv}; run: python suitectl.py install "
                                f"--tier gpu-tts" if not chatterbox_python.is_file() else ""),
            readiness_timeout=float(env.get("CHATTERBOX_BOOT_TIMEOUT", "300")),
            markers=(str(tts_dir / "server.py"),),
            verify=_verify_hook(cbx_venv,
                                ("fastapi", "uvicorn", "soundfile", "torch", "chatterbox"),
                                "gpu-tts", "chatterbox",
                                env=lambda: chatterbox_launch_env(config,
                                                                  config.service_environment())),
        ),
    }
    return specs


ALIASES = {"obs": "observatory", "web": "observatory", "stt": "sidecar",
           "stt-sidecar": "sidecar", "tts": "chatterbox", "gpu-tts": "chatterbox"}


def normalize_service(name: str) -> str:
    return ALIASES.get(name.strip().lower(), name.strip().lower())


def start_voice_setting(config: SuiteConfig) -> bool:
    """The Settings page's "Start voice with the suite" switch (operator_settings.yaml
    ``suite.start_voice``, default ON). Read-only and fail-open to ON: a missing or unreadable
    settings file must never be the reason voice silently stops starting."""
    path = Path(os.environ.get(
        "OBSERVATORY_OPERATOR_SETTINGS_PATH",
        str(config.root / "agent_observatory" / "config" / "operator_settings.yaml")))
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return True
    try:
        import yaml
    except ImportError:
        # The host python may lack PyYAML (suitectl runs on it): read this one key by hand
        # rather than silently ignoring an OFF switch.
        return _start_voice_from_text(text)
    try:
        data = yaml.safe_load(text) or {}
    except Exception:
        return True
    suite = data.get("suite") if isinstance(data, dict) else None
    value = suite.get("start_voice", True) if isinstance(suite, dict) else True
    return value is not False


def _start_voice_from_text(text: str) -> bool:
    """``suite.start_voice`` from the settings YAML without a YAML library — the block form the
    settings store writes (``suite:`` then an indented ``start_voice: false``) or a flow mapping.
    Anything else reads as ON."""
    import re
    off = r"(?:false|no|off)"
    flow = re.search(r"^['\"]?suite['\"]?:\s*\{[^}]*\bstart_voice['\"]?:\s*" + off + r"\b",
                     text, re.M | re.I)
    if flow:
        return False
    in_suite = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            in_suite = re.match(r"['\"]?suite['\"]?:\s*(#.*)?$", line.rstrip()) is not None
            continue
        if in_suite and re.match(r"\s+['\"]?start_voice['\"]?:\s*" + off + r"\s*(#.*)?$", line, re.I):
            return False
    return True


def enabled_order(config: SuiteConfig) -> list[str]:
    """What a plain ``start`` brings up: ptyd + observatory always; the voice services when the
    Settings switch is on — vtt / sidecar per the config's voice flags, and Chatterbox when the
    config turns it on OR its environment is installed (the installer asked, and you said yes)."""
    order = ["ptyd", "observatory"]
    if not start_voice_setting(config):
        return order
    if config.voice_in:
        order.append("vtt")
    if config.voice:
        order.append("sidecar")
    if config.gpu_tts or venv_python(chatterbox_venv(config)).is_file():
        order.append("chatterbox")
    return order


def known_bin_dirs() -> list[str]:
    """The observatory's declared install directories — the SAME list a spawn falls back to.

    Proxied (not re-derived) for the same reason ``resolved_cli`` is: detection must answer with
    the resolver's own contract, or the doctor and the launcher can disagree about where a CLI is.
    Degrades to ``[]`` rather than raising — an installer that cannot import the observatory still
    reports what it CAN see (PATH), it just loses the off-PATH refinement.
    """
    try:
        from agent_observatory.observatory.config import known_bin_dirs as _dirs
        return list(_dirs())
    except Exception:
        return []


def resolved_cli(command: str, *, search_path: str | None = None,
                 runtime: str | None = None) -> str:
    """Use the observatory's existing PATHEXT-aware resolution seam.

    ``command`` is what the runtime DECLARES — usually a bare name, but for a runtime
    that names its own launcher (the in-repo wavefront harness) an absolute path, which
    ``resolve_agent_bin`` honours when it exists.  ``runtime`` names the CREW_RUNTIMES
    key so the ``<RUNTIME>_BIN`` env override resolves for a runtime whose key and
    command differ (``antigravity``/``agy``, ``local``/``wavefront``); it defaults to
    the command, which is the historical behaviour.
    """
    try:
        from agent_observatory.observatory.config import resolve_agent_bin
        return resolve_agent_bin(command, runtime=runtime or command, search_path=search_path)
    except Exception:
        return shutil.which(command, path=search_path) or command

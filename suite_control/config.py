"""Machine-local suitectl configuration with field-level provenance."""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import tomllib

from .ports import (
    OBS_LOGFILE,
    OBS_PIDFILE,
    OBSERVATORY_PORT,
    PTYD_LOGFILE,
    PTYD_PIDFILE,
    PTYD_PORT,
    SIDECAR_LOGFILE,
    SIDECAR_PIDFILE,
    SIDECAR_PORT,
    VTT_LOGFILE,
    VTT_PIDFILE,
    VTT_PORT,
    assert_no_v1_ports,
)


DEFAULTS: dict[str, Any] = {
    "observatory_host": "127.0.0.1",
    "observatory_port": OBSERVATORY_PORT,
    "ptyd_host": "127.0.0.1",
    "ptyd_port": PTYD_PORT,
    # ptyd's live-session cap. 96 = 50 working agent panes (the Observatory's validated capacity
    # target, capacity card 2 / train run 2026-11-21_0001) plus the operator's own panes and the
    # crew/train role panes, with headroom so a 50-pane test or a busy day never meets
    # "session cap reached". Each session costs only a bounded ring in ptyd; the panes' own CLIs
    # (~150-300 MB each) are the real budget. Was 32, below 50 + the operator's own.
    "ptyd_max_sessions": 96,
    "vtt_host": "127.0.0.1",
    "vtt_port": VTT_PORT,
    "sidecar_host": "127.0.0.1",
    "sidecar_port": SIDECAR_PORT,
    "chatterbox_host": "127.0.0.1",
    "chatterbox_port": 8095,
    "voice": True,
    "voice_in": True,
    "gpu_tts": False,
    "extra_path": [],
    "browser_timeout": 30,
    "kokoro_voice": "af_heart",
    # The voice set the installer provisions (PLAN_TTS_VOICE_SETTINGS.md). Kokoro's voices all live
    # in ONE voices file, so the installer does not fetch these per-voice — it VERIFIES they are
    # present in the file it fetched. am_michael is the male voice that took over piper
    # en_US-ryan-high's role when TTS-2 (2026-07-16) removed piper.
    "kokoro_voices": ["af_heart", "am_michael"],
    "chatterbox_preload": "original,turbo",
    "vtt_nemotron_dir": "",
    # V2-distinct names so a user-global or absolute lookup never collides with V1's
    # obs_suite.*/ptyd_suite.* identity files.
    "ptyd_pidfile": PTYD_PIDFILE,
    "ptyd_logfile": PTYD_LOGFILE,
    "obs_pidfile": OBS_PIDFILE,
    "obs_logfile": OBS_LOGFILE,
    "vtt_pidfile": VTT_PIDFILE,
    "vtt_logfile": VTT_LOGFILE,
    "sidecar_pidfile": SIDECAR_PIDFILE,
    "sidecar_logfile": SIDECAR_LOGFILE,
}

ENV_FIELDS = {
    "OBSERVATORY_HOST": "observatory_host",
    "OBSERVATORY_PORT": "observatory_port",
    "PTYD_HOST": "ptyd_host",
    "PTYD_PORT": "ptyd_port",
    "PTYD_MAX_SESSIONS": "ptyd_max_sessions",
    "VTT_HOST": "vtt_host",
    "VTT_PORT": "vtt_port",
    "STT_HOST": "sidecar_host",
    "STT_PORT": "sidecar_port",
    "CHATTERBOX_HOST": "chatterbox_host",
    "CHATTERBOX_PORT": "chatterbox_port",
    "SUITE_VOICE": "voice",
    "SUITE_VOICE_IN": "voice_in",
    "SUITE_GPU_TTS": "gpu_tts",
    "SUITE_EXTRA_PATH": "extra_path",
    "SUITE_BROWSER_TIMEOUT": "browser_timeout",
    "KOKORO_VOICE": "kokoro_voice",
    "KOKORO_VOICES": "kokoro_voices",
    "CHATTERBOX_PRELOAD": "chatterbox_preload",
    "VTT_NEMOTRON_DIR": "vtt_nemotron_dir",
    "SUITE_PTYD_PIDFILE": "ptyd_pidfile",
    "SUITE_PTYD_LOGFILE": "ptyd_logfile",
    "SUITE_OBS_PIDFILE": "obs_pidfile",
    "SUITE_OBS_LOGFILE": "obs_logfile",
    "SUITE_VTT_PIDFILE": "vtt_pidfile",
    "SUITE_VTT_LOGFILE": "vtt_logfile",
    "SUITE_SIDECAR_PIDFILE": "sidecar_pidfile",
    "SUITE_SIDECAR_LOGFILE": "sidecar_logfile",
}

FIELD_ENV = {field_name: env_name for env_name, field_name in ENV_FIELDS.items()}

INT_FIELDS = {
    "observatory_port", "ptyd_port", "ptyd_max_sessions", "vtt_port",
    "sidecar_port", "chatterbox_port", "browser_timeout",
}

# The fields whose values are ports this checkout binds or dials. `chatterbox_port` is
# deliberately included even though 8095 is shared/unremapped: if someone points it at a
# V1 port the refusal is still the right answer.
PORT_FIELDS = (
    "observatory_port", "ptyd_port", "vtt_port", "sidecar_port", "chatterbox_port",
)

# Service-env variables that carry a port and are read by the services we launch. Every
# one is written by `service_environment()`; they are re-scanned there so an inherited
# variable that no config field owns cannot smuggle a V1 target through.
_SERVICE_ENV_V1_GUARDED = (
    "OBSERVATORY_PORT", "PTYD_PORT", "PTYD_BASE", "PTYD_WS_BASE",
    "VTT_PORT", "STT_PORT", "CHATTERBOX_PORT",
)
BOOL_FIELDS = {"voice", "voice_in", "gpu_tts"}
LIST_FIELDS = {"extra_path", "kokoro_voices"}


def _convert(field_name: str, value: Any) -> Any:
    if field_name in INT_FIELDS:
        value = int(value)
        if value <= 0:
            raise ValueError(f"{field_name} must be positive")
        return value
    if field_name in BOOL_FIELDS:
        if isinstance(value, bool):
            return value
        normalized = str(value).strip().lower()
        if normalized in {"1", "true", "yes", "on", "enabled"}:
            return True
        if normalized in {"0", "false", "no", "off", "disabled"}:
            return False
        raise ValueError(f"{field_name} must be a boolean, got {value!r}")
    if field_name in LIST_FIELDS:
        if isinstance(value, (list, tuple)):
            return [str(item) for item in value if str(item)]
        separator = os.pathsep if field_name == "extra_path" else ","
        return [part.strip() for part in str(value).split(separator) if part.strip()]
    return str(value)


def _source_label(field_name: str, provenance: str) -> str:
    """Name the concrete input a resolved value came from, for the V1 refusal message."""
    env_name = FIELD_ENV.get(field_name)
    if provenance == "environment" and env_name:
        return f"inherited environment variable {env_name}"
    if provenance == ".suite.local.env" and env_name:
        return f".suite.local.env ({env_name})"
    if provenance == "CLI":
        return f"--{field_name.replace('_', '-')} on the command line"
    if provenance == "default":
        return "built-in default"
    return provenance


def _parse_env_file(path: Path, inherited: Mapping[str, str]) -> dict[str, str]:
    """Read the legacy POSIX config without requiring Bash.

    On POSIX, ``/bin/sh`` preserves useful machine-local constructs such as nvm
    PATH bootstrapping.  On Windows a conservative dotenv parser keeps simple
    ``export NAME=value`` files useful; cross-platform PATH additions belong in
    ``suite.local.toml``'s ``suite.extra_path`` field.
    """
    if not path.is_file():
        return {}
    if os.name == "posix" and Path("/bin/sh").exists():
        command = 'set -a; . "$1"; env -0'
        completed = subprocess.run(
            ["/bin/sh", "-c", command, "suitectl-env", str(path)],
            env=dict(inherited), cwd=str(path.parent), capture_output=True, check=False,
        )
        if completed.returncode:
            detail = completed.stderr.decode("utf-8", "replace").strip()
            raise ValueError(f"cannot load {path}: {detail or 'shell returned non-zero'}")
        loaded: dict[str, str] = {}
        for item in completed.stdout.split(b"\0"):
            if b"=" not in item:
                continue
            key, value = item.split(b"=", 1)
            loaded[key.decode("utf-8", "surrogateescape")] = value.decode(
                "utf-8", "surrogateescape"
            )
        return loaded

    loaded = dict(inherited)
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        try:
            parts = shlex.split(value, posix=True)
            value = parts[0] if len(parts) == 1 else value
        except ValueError:
            value = value.strip().strip('"\'')
        loaded[key] = os.path.expandvars(value)
    return loaded


def _toml_fields(document: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten the documented TOML schema into canonical fields."""
    out: dict[str, Any] = {}
    suite = document.get("suite", {})
    ports = document.get("ports", {})
    tiers = document.get("tiers", document.get("tier", {}))
    if isinstance(suite, Mapping):
        for key in ("extra_path", "browser_timeout"):
            if key in suite:
                out[key] = suite[key]
    if isinstance(ports, Mapping):
        aliases = {"observatory": "observatory_port", "ptyd": "ptyd_port",
                   "vtt": "vtt_port", "sidecar": "sidecar_port",
                   "stt": "sidecar_port", "chatterbox": "chatterbox_port"}
        for key, target in aliases.items():
            if key in ports:
                out[target] = ports[key]
    if isinstance(tiers, Mapping):
        for key in BOOL_FIELDS:
            if key in tiers:
                out[key] = tiers[key]
    models = document.get("models", {})
    if isinstance(models, Mapping):
        for key in ("kokoro_voice", "kokoro_voices", "chatterbox_preload",
                    "vtt_nemotron_dir"):
            if key in models:
                out[key] = models[key]
    services = document.get("services", {})
    if isinstance(services, Mapping):
        for name, table in services.items():
            if not isinstance(table, Mapping):
                continue
            canonical = "sidecar" if name in {"stt", "stt_sidecar"} else str(name)
            if "port" in table and f"{canonical}_port" in DEFAULTS:
                out[f"{canonical}_port"] = table["port"]
            if "host" in table and f"{canonical}_host" in DEFAULTS:
                out[f"{canonical}_host"] = table["host"]
    # Flat canonical keys are accepted as a convenience for generated configs.
    for key in DEFAULTS:
        if key in document:
            out[key] = document[key]
    return out


@dataclass(slots=True)
class SuiteConfig:
    root: Path
    values: dict[str, Any]
    provenance: dict[str, str]
    environment: dict[str, str] = field(repr=False)
    config_path: Path | None = None

    def __getattr__(self, name: str) -> Any:
        try:
            return self.values[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    @property
    def hf_cache(self) -> Path:
        """The repo-contained HF cache every ML component shares (plan A1).

        ``HF_HOME`` is the cache root and the hub lives at ``<cache>/hub`` — the installer
        warms into the same dirs the runtime reads. Kokoro no longer rides this cache (it
        is plain files under :attr:`kokoro_assets` since the kokoro-onnx swap); the other
        HF-backed components (chatterbox, VTT) still do.
        """
        return self.root / "agent_observatory" / "voice" / "models" / "hf_cache"

    @property
    def kokoro_assets(self) -> Path:
        """The repo-contained dir holding kokoro-onnx's two files (the model + the voices).

        Must match ``voice/tts_kokoro.py``'s ``_ASSETS`` exactly — the installer writes the
        files the runtime reads. Plain checksummed downloads, not an HF snapshot: kokoro-onnx
        needs no hub at all, which is what lets the runtime stay network-free without any
        offline env flags.
        """
        return self.root / "agent_observatory" / "voice" / "models" / "kokoro_onnx"

    def service_environment(self) -> dict[str, str]:
        env = dict(self.environment)
        # TERMINAL-POISON SCRUB (live 2026-07-24): a supervisor crew deploy-restarts the suite from
        # INSIDE an agent pane, and agent CLIs run their tool shell with NO_COLOR=1 and TERM=dumb
        # (kimi observed live; codex documented in the wavefront c9421ae fix). Started that way, the
        # observatory inherits both, and every pane it then spawns launches its CLI colourless — the
        # whole live grid silently de-colours after each crew-driven restart. The services' env is
        # ours to curate, exactly like the pane env: colour suppression belongs to the OPERATOR's
        # terminal, never to a service that renders panes for the browser grid.
        for poison in ("NO_COLOR", "CLICOLOR", "CLICOLOR_FORCE", "FORCE_COLOR"):
            env.pop(poison, None)
        if env.get("TERM", "") in ("", "dumb"):
            env["TERM"] = "xterm-256color"
        extra = [str((Path(p).expanduser() if Path(p).expanduser().is_absolute()
                      else self.root / Path(p)).resolve()) for p in self.extra_path]
        if extra:
            env["PATH"] = os.pathsep.join([*extra, env.get("PATH", "")])
        # Runtime is NETWORK-FREE (ledger #12/#14): point every ML library at the
        # repo cache the installer warms, BEFORE it is imported, and forbid fetching.
        # A missing asset must fail/degrade honestly, never trigger a runtime download.
        # Overridable: an operator who really wants a runtime fetch sets HF_HUB_OFFLINE=0.
        env.setdefault("HF_HOME", str(self.hf_cache))
        env.setdefault("HF_HUB_CACHE", str(self.hf_cache / "hub"))
        env.setdefault("TORCH_HOME", str(self.root / ".cache" / "torch"))
        env.setdefault("HF_HUB_OFFLINE", "1")
        env.setdefault("TRANSFORMERS_OFFLINE", "1")
        env.update({
            "OBSERVATORY_HOST": self.observatory_host,
            "OBSERVATORY_PORT": str(self.observatory_port),
            "PTYD_HOST": self.ptyd_host,
            "PTYD_PORT": str(self.ptyd_port),
            "PTYD_MAX_SESSIONS": str(self.ptyd_max_sessions),
            "PTYD_BASE": f"http://127.0.0.1:{self.ptyd_port}",
            # PTYD_WS_BASE was NOT overwritten here, and observatory/config.py only derives
            # it from PTYD_BASE when the variable is absent. So an inherited
            # PTYD_WS_BASE=ws://127.0.0.1:8032 survived into the service env and every pane
            # websocket dialled the live V1 daemon while the HTTP side was correctly on V2.
            "PTYD_WS_BASE": f"ws://127.0.0.1:{self.ptyd_port}",
            "VTT_HOST": self.vtt_host,
            "VTT_PORT": str(self.vtt_port),
            "STT_HOST": self.sidecar_host,
            "STT_PORT": str(self.sidecar_port),
            "CHATTERBOX_HOST": self.chatterbox_host,
            "CHATTERBOX_PORT": str(self.chatterbox_port),
            "SUITE_VOICE": "1" if self.voice else "0",
            "SUITE_VOICE_IN": "1" if self.voice_in else "0",
            "SUITE_GPU_TTS": "1" if self.gpu_tts else "0",
            "SUITE_BROWSER_TIMEOUT": str(self.browser_timeout),
            "KOKORO_VOICE": self.kokoro_voice,
            "KOKORO_VOICES": ",".join(self.kokoro_voices),
            "CHATTERBOX_PRELOAD": self.chatterbox_preload,
        })
        # The voice sidecar proxies engine=chatterbox to the Chatterbox server; it used to dial
        # its hard default :8095 whatever chatterbox_port said, so a relocated or isolated
        # Chatterbox was unreachable (found by the 2026-10-30 isolated install trial). An
        # explicitly inherited CHATTERBOX_URL still wins.
        env.setdefault("CHATTERBOX_URL", f"http://{self.chatterbox_host}:{self.chatterbox_port}")
        if self.vtt_nemotron_dir:
            env["VTT_NEMOTRON_DIR"] = self.vtt_nemotron_dir
        # Last gate before the value reaches a child process. `load_config` already refused
        # V1 ports at the FIELD level; this catches an inherited *derived* variable that no
        # field owns (PTYD_WS_BASE was exactly that until the line above).
        assert_no_v1_ports(
            (f"service env {key}", env[key], "inherited environment (not owned by any config field)")
            for key in _SERVICE_ENV_V1_GUARDED
            if key in env
        )
        return env


def load_config(
    root: Path | str,
    *,
    environ: Mapping[str, str] | None = None,
    config_path: Path | str | None = None,
    overrides: Mapping[str, Any] | None = None,
    allow_v1_ports: bool = False,
) -> SuiteConfig:
    """Load defaults < legacy env file < TOML < inherited env < CLI overrides.

    Precedence is unchanged. What is NOT negotiable is the result: unless
    ``allow_v1_ports`` is set (tests that assert the refusal itself), a resolved port in
    the V1 namespace raises :class:`~.ports.V1PortRefused` naming the input that produced
    it, rather than letting this checkout bind or dial the live protected suite.
    """
    root = Path(root).resolve()
    inherited = dict(os.environ if environ is None else environ)
    values = {key: _convert(key, value) for key, value in DEFAULTS.items()}
    provenance = {key: "default" for key in values}

    legacy_path = root / ".suite.local.env"
    legacy_env = _parse_env_file(legacy_path, inherited)
    service_env = dict(legacy_env or inherited)
    for env_name, field_name in ENV_FIELDS.items():
        if env_name in legacy_env and legacy_env.get(env_name) != inherited.get(env_name):
            values[field_name] = _convert(field_name, legacy_env[env_name])
            provenance[field_name] = ".suite.local.env"

    chosen_path = Path(config_path).resolve() if config_path else root / "suite.local.toml"
    if chosen_path.is_file():
        with chosen_path.open("rb") as handle:
            fields = _toml_fields(tomllib.load(handle))
        for field_name, value in fields.items():
            values[field_name] = _convert(field_name, value)
            provenance[field_name] = chosen_path.name

    for env_name, field_name in ENV_FIELDS.items():
        if env_name in inherited:
            values[field_name] = _convert(field_name, inherited[env_name])
            provenance[field_name] = "environment"
    for field_name, value in (overrides or {}).items():
        if value is not None:
            if field_name not in DEFAULTS:
                raise ValueError(f"unknown config field: {field_name}")
            values[field_name] = _convert(field_name, value)
            provenance[field_name] = "CLI"

    if not allow_v1_ports:
        assert_no_v1_ports(
            (field_name, values[field_name], _source_label(field_name, provenance[field_name]))
            for field_name in PORT_FIELDS
        )

    return SuiteConfig(root, values, provenance, service_env, chosen_path if chosen_path.is_file() else None)

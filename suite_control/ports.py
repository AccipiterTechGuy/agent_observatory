"""Authoritative V2 runtime port namespace and process-identity names.

This is the single source of truth for the isolated V2 suite. V1 (the live
``agent_observatory_v1`` checkout) owns 80xx; this V2 checkout owns 81xx.
Runtime code and launchers MUST default to these values — never silently fall
back to a V1 port when a V2 env var is absent.

V1 ports remain listed only so regression tests can fail closed if launch,
teardown, or config ever resolves them again.
"""

from __future__ import annotations

import re
from typing import Iterable

# --- V2 runtime ports (this checkout's production defaults) -----------------
OBSERVATORY_PORT = 8131
PTYD_PORT = 8132
WEB_PORT = 8121          # standalone pty_terminal webapp
STANDALONE_PTYD_PORT = 8122  # standalone/dev ptyd (not the suite daemon)
VTT_PORT = 8177
SIDECAR_PORT = 8178
# Shared external model services are intentionally NOT remapped (local LLM 4000,
# Wavefront 8090, optional chatterbox GPU TTS 8095) unless this checkout owns them.

# --- Distinct process / file identity (repo-relative; never collide with V1) -
PTYD_PIDFILE = "ptyd.pid"
PTYD_LOGFILE = "ptyd.log"
OBS_PIDFILE = "obs.pid"
OBS_LOGFILE = "obs.log"
VTT_PIDFILE = "vtt.pid"
VTT_LOGFILE = "vtt.log"
SIDECAR_PIDFILE = "sidecar.pid"
SIDECAR_LOGFILE = "sidecar.log"

# User-global names that must differ from V1's when installed into ~/.config etc.
DESKTOP_START = "Agent-Observatory-V2.desktop"
DESKTOP_STOP = "Agent-Observatory-V2-Stop.desktop"
DESKTOP_START_NAME = "Agent Observatory V2"
DESKTOP_STOP_NAME = "Stop Agent Observatory V2"
SYSTEMD_SIDECAR_UNIT = "holo-stt-sidecar-v2.service"
SYSTEMD_VTT_UNIT = "vtt-transcript-v2.service"

# --- V1 ports that runtime V2 must never default to -------------------------
V1_OBSERVATORY_PORT = 8031
V1_PTYD_PORT = 8032
V1_WEB_PORT = 8021
V1_STANDALONE_PTYD_PORT = 8022
V1_VTT_PORT = 8077
V1_SIDECAR_PORT = 8078

V1_PORTS = frozenset({
    V1_OBSERVATORY_PORT,
    V1_PTYD_PORT,
    V1_WEB_PORT,
    V1_STANDALONE_PTYD_PORT,
    V1_VTT_PORT,
    V1_SIDECAR_PORT,
})

V2_PORTS = frozenset({
    OBSERVATORY_PORT,
    PTYD_PORT,
    WEB_PORT,
    STANDALONE_PTYD_PORT,
    VTT_PORT,
    SIDECAR_PORT,
})

# Filenames / unit stems that identify the *other* suite (V1). A V2 stop/teardown
# path must never resolve these as its own identity.
V1_IDENTITY_NAMES = frozenset({
    "obs_suite.pid", "obs_suite.log",
    "ptyd_suite.pid", "ptyd_suite.log",
    "vtt_suite.pid", "vtt_suite.log",
    "sidecar_suite.pid", "sidecar_suite.log",
    "Agent-Observatory.desktop",
    "Agent-Observatory-Stop.desktop",
    "holo-stt-sidecar.service",
    "vtt-transcript.service",
})

V2_IDENTITY_NAMES = frozenset({
    PTYD_PIDFILE, PTYD_LOGFILE,
    OBS_PIDFILE, OBS_LOGFILE,
    VTT_PIDFILE, VTT_LOGFILE,
    SIDECAR_PIDFILE, SIDECAR_LOGFILE,
    DESKTOP_START, DESKTOP_STOP,
    SYSTEMD_SIDECAR_UNIT, SYSTEMD_VTT_UNIT,
})


# --- Fail-closed refusal of V1 ports ----------------------------------------
# Normal config precedence (default < file < environment < CLI) is DELIBERATELY left
# alone: reversing it globally so a file always beats the environment would break every
# legitimate `PTYD_PORT=… suitectl start`. What is added instead is a one-way rule with
# no override — whatever the precedence chain resolved, if the RESULT names a V1 port the
# process refuses to run and says which input produced it. An inherited `PTYD_PORT=8032`
# (exported into every pane by V1's own launcher) is the live hazard this closes: it beats
# `suite.local.toml`, and a V2 daemon started with it reads and writes the operator's real
# V1 panes.

class V1PortRefused(RuntimeError):
    """A resolved runtime value names a V1 port. V2 must refuse rather than start."""


_PORT_IN_TEXT = re.compile(r"(?<![\d.])(\d{4,5})(?![\d.])")


def v1_ports_in(value: object) -> set[int]:
    """Every V1 port named by ``value`` — an int, or a string/URL that contains one."""
    if isinstance(value, bool) or value is None:
        return set()
    if isinstance(value, int):
        return {value} & V1_PORTS
    return {int(found) for found in _PORT_IN_TEXT.findall(str(value))} & V1_PORTS


def assert_no_v1_ports(resolved: Iterable[tuple[str, object, str]]) -> None:
    """Raise :class:`V1PortRefused` if any resolved value names a V1 port.

    ``resolved`` yields ``(label, value, source)``. Every offender is reported, each
    naming the input it came from, so the operator can unset exactly the right thing.
    """
    offences = [
        f"  {label} = {value!r}  ->  V1 port(s) {sorted(hits)}  (source: {source})"
        for label, value, source in resolved
        if (hits := v1_ports_in(value))
    ]
    if offences:
        raise V1PortRefused(
            "refusing to run: this V2 checkout resolved V1 ports, which belong to the "
            "live protected suite.\n" + "\n".join(offences)
            + f"\nClear the offending input(s) or move them into the V2 namespace "
              f"{sorted(V2_PORTS)}."
        )


def observatory_url(host: str = "127.0.0.1", port: int | None = None) -> str:
    return f"http://{host}:{port if port is not None else OBSERVATORY_PORT}"


def ptyd_url(host: str = "127.0.0.1", port: int | None = None) -> str:
    return f"http://{host}:{port if port is not None else PTYD_PORT}"


def sidecar_url(host: str = "127.0.0.1", port: int | None = None) -> str:
    return f"http://{host}:{port if port is not None else SIDECAR_PORT}"


def vtt_url(host: str = "127.0.0.1", port: int | None = None) -> str:
    return f"http://{host}:{port if port is not None else VTT_PORT}"

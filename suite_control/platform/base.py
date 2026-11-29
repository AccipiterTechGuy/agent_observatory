"""OS-neutral base classes for the suite_control platform seam.

Lives in the ``platform/`` package ROOT, not in an OS folder: everything here is pure
psutil/stdlib and is loaded on every OS. The OS folders subclass these.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import psutil


def tcp_listener_pids(port: int) -> set[int]:
    """Shared psutil listener probe; permission errors remain visible to callers."""
    return {c.pid for c in psutil.net_connections(kind="tcp")
            if c.laddr and c.laddr.port == port and c.status == psutil.CONN_LISTEN
            and c.pid is not None}


class ProcessBackend:
    """Detached spawn + verified-tree termination. Overridden per OS."""

    name = "generic"

    def popen(self, argv: Sequence[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        raise NotImplementedError

    def terminate(self, process: psutil.Process, *, group_owned: bool) -> None:
        """Terminate a verified root and every child, escalating after a grace period."""
        if not process.is_running():
            return
        descendants = process.children(recursive=True)
        for child in reversed(descendants):
            try:
                child.terminate()
            except psutil.Error:
                pass
        try:
            process.terminate()
        except psutil.Error:
            pass
        _, alive = psutil.wait_procs([*descendants, process], timeout=2.0)
        for item in alive:
            try:
                item.kill()
            except psutil.Error:
                pass
        psutil.wait_procs(alive, timeout=2.0)

    def pid_alive(self, pid: int) -> bool:
        """Liveness probe that does not need signals (psutil works on every OS)."""
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            return psutil.Process(pid).is_running()
        except (psutil.Error, OSError, ValueError):
            return False


@dataclass(frozen=True)
class CapabilityRow:
    """One capability and its truth label (PLAN_CROSS_PLATFORM_INSTALL §1 rule 3).

    ``status`` is one of exactly three vocabulary items — ``supported``,
    ``expected-ok-untested``, ``unsupported: <reason>`` — never a suite-wide flag.
    ``note`` is operator context and carries no truth of its own.
    """

    capability: str
    status: str
    note: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"capability": self.capability, "status": self.status, "note": self.note}


@dataclass(frozen=True)
class HostFlavor:
    """A sub-flavour of the running OS that changes what the suite can honestly claim.

    Today the only flavour is WSL (Linux kernel hosted by Windows), built in
    ``platform/linux/wsl.py`` and reached through ``platform.detect_host_flavor()``.
    The dataclass lives here — in the OS-neutral base — so shared code (``manager.py``)
    can consume it without importing any OS folder.

    ``kind`` is the machine-readable flavour: ``"wsl2"`` / ``"wsl1"`` /
    ``"wsl-undetermined"``. ``refused`` marks a flavour the suite refuses to run on;
    when it is set, ``refusal`` and ``fix`` carry the loud operator message.
    """

    kind: str
    label: str                       # "linux (WSL2 on Windows — kernel …)"
    section_title: str               # "windows/wsl2 capability truth:"
    capabilities: tuple[CapabilityRow, ...] = ()
    #: Operator-fixable hazards (e.g. a checkout on a 9p Windows drive). Warnings are
    #: NOT capability truth: they never flip a row and never change an exit code.
    warnings: tuple[str, ...] = ()
    refused: bool = False
    refusal: str = ""
    fix: str = ""
    detail: dict[str, str] | None = None

    def as_dict(self) -> dict[str, object]:
        report: dict[str, object] = {
            "kind": self.kind, "label": self.label, "section": self.section_title,
            "refused": self.refused,
            "capabilities": [row.as_dict() for row in self.capabilities],
        }
        if self.warnings:
            report["warnings"] = list(self.warnings)
        if self.refused:
            report["refusal"] = self.refusal
            report["fix"] = self.fix
        if self.detail:
            report["detail"] = dict(self.detail)
        return report


class DesktopIntegration:
    """Generates the OS's launcher entries (``.desktop`` / ``.command`` / ``.lnk``)."""

    name = "generic"
    supported = False

    def generate_entries(self, root: Path, output_dir: Path) -> list[Path]:
        """Write launcher entries for the checkout at ``root``; return what was written.

        The unsupported default writes nothing and returns ``[]`` — callers report
        "no desktop integration on this OS" rather than emitting entries the OS
        cannot use.
        """
        return []

    def generate_service_units(self, root: Path, output_dir: Path) -> list[Path]:
        """Write the OS's user-service units for the checkout at ``root``.

        Same contract as :meth:`generate_entries`. It lives on this class rather than in
        a new factory because it is the same capability — turning a checkout path into
        the OS's own launcher format — and the platform module deliberately has one
        decision point per capability.
        """
        return []

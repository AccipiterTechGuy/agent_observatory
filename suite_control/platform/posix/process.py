"""POSIX process backend — process groups and signals (Linux + macOS).

Moved verbatim out of ``suite_control/process.py`` (train card W4, 2026-07-19): the
behaviour is unchanged, only its home is. This module is imported ONLY from
``suite_control/platform/__init__.py``, inside the POSIX branch.
"""

from __future__ import annotations

import os
import signal
import subprocess
from typing import Any, Sequence

import psutil

from ..base import ProcessBackend


class PosixBackend(ProcessBackend):
    name = "posix"

    def popen(self, argv: Sequence[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        return subprocess.Popen(list(argv), start_new_session=True, **kwargs)

    def terminate(self, process: psutil.Process, *, group_owned: bool) -> None:
        if not group_owned:
            super().terminate(process, group_owned=False)
            return
        try:
            descendants = process.children(recursive=True)
            pgid = os.getpgid(process.pid)
            if pgid != process.pid:
                super().terminate(process, group_owned=False)
                return
            os.killpg(pgid, signal.SIGTERM)
            _, alive = psutil.wait_procs([*descendants, process], timeout=2.0)
            if alive:
                os.killpg(pgid, signal.SIGKILL)
                for item in alive:
                    try:
                        item.kill()
                    except psutil.Error:
                        pass
                psutil.wait_procs(alive, timeout=2.0)
        except (ProcessLookupError, PermissionError, psutil.Error):
            super().terminate(process, group_owned=False)

"""Windows process backend — detached process groups via creationflags.

Moved verbatim out of ``suite_control/process.py`` (train card W4, 2026-07-19). This
module is imported ONLY from ``suite_control/platform/__init__.py``, inside the win32
branch — it is never imported on Linux or macOS, where ``subprocess.CREATE_NEW_PROCESS_GROUP``
does not exist.
"""

from __future__ import annotations

import subprocess
from typing import Any, Sequence

from ..base import ProcessBackend


class WindowsBackend(ProcessBackend):
    name = "windows-psutil"

    def popen(self, argv: Sequence[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
        return subprocess.Popen(list(argv), creationflags=flags, **kwargs)

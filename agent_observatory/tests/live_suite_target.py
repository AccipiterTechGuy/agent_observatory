"""Resolve the LIVE suite target for the tests that drive a real daemon.

Four modules in this tree are not stubs — they spawn real PTY sessions, type into them,
resize them and kill them. Every one of them used to carry
``os.environ.setdefault("PTYD_BASE", "http://127.0.0.1:8032")`` or a literal
``http://127.0.0.1:8031``, which is **V1**: the live, protected suite that holds the
operator's real panes. Running the V2 test tree on a box where V1 is up therefore drove
production, and ``test_mt_concurrent.py`` in particular spawned four agent CLIs there.

Two rules, and they are different on purpose:

* **The default is this checkout's own config** (V2's 8131/8132), never a literal.
* **A resolved V1 port is REFUSED, not skipped.** A skip is indistinguishable from "the
  suite is not up", which is exactly the wrong message: the real answer is "you were one
  step from driving the protected suite". The refusal names the value's source.

``suite_control.ports`` is the single source of truth for both port namespaces. It is
loaded by file path rather than by adding the repo root to ``sys.path`` — the repo root
carries its own ``tests/``, ``scripts/`` and ``static/`` directories which would shadow
this package's (the same shadowing trap ``tests/conftest.py`` documents).
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parent.parent          # …/agent_observatory
REPO_ROOT = PKG_ROOT.parent                                 # …/<checkout>

if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))


def _load_suite_ports():
    path = REPO_ROOT / "suite_control" / "ports.py"
    spec = importlib.util.spec_from_file_location("_suite_ports_for_tests", path)
    if spec is None or spec.loader is None:            # pragma: no cover - packaging error
        raise RuntimeError(f"cannot load the port namespace from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ports = _load_suite_ports()
V1_PORTS = ports.V1_PORTS
V2_PORTS = ports.V2_PORTS
assert_no_v1_ports = ports.assert_no_v1_ports


def ptyd_base() -> str:
    """The ptyd base URL these tests may drive, defaulted to V2 and refused if V1.

    Also pins ``PTYD_BASE`` in ``os.environ`` before ``observatory.config`` is imported,
    which is the only moment that variable is read.
    """
    from observatory import config  # noqa: PLC0415 - must run after the sys.path insert

    resolved = os.environ.setdefault("PTYD_BASE", config.PTYD_BASE)
    assert_no_v1_ports([("PTYD_BASE", resolved, "environment or observatory.config")])
    return resolved


def observatory_url() -> str:
    """The observatory base URL these tests may drive, defaulted to V2 and refused if V1."""
    from observatory import config  # noqa: PLC0415

    resolved = os.environ.get("OBS_URL", f"http://{config.HOST}:{config.PORT}")
    assert_no_v1_ports([("OBS_URL", resolved, "environment or observatory.config")])
    return resolved

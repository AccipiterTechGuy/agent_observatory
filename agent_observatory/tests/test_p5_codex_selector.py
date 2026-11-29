"""P5 leftovers — transcript resolution via open fds must keep the observer read-only.

(The /talk selector-relocation half retired on 2026-10-30 with the browser HologramChat.)
"""
from __future__ import annotations

import app

_ROOT = app._PKG_ROOT


def test_observer_stays_read_only_after_fd_change():
    # the new /proc/<pid>/fd reads (os.listdir/os.readlink) must NOT trip the read-only self-check.
    tp = _ROOT / "observatory" / "transcript.py"
    violations = app._scan_ast_for_mutation(tp, tp.read_text(encoding="utf-8"))
    assert violations == [], "transcript.py must stay read-only: " + repr(violations)

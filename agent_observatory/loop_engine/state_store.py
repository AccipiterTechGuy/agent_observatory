"""Per-pane DURABLE state — a single ``state.json`` rewritten atomically, ONLY when something changed
(dirty-flag, never per-tick: a quiet tick writes zero bytes). The volatile change-detection baseline
(last_visual_state / size / mtime) lives in runner RAM and never reaches disk.

The file holds the subset that must survive a restart: retry schedules, fingerprints, loop-protection
fire history — so an in-flight wait resumes, a stale error won't re-fire, and a crash-loop can't be
reset by bouncing the process.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Optional

from common import atomic as _atomic

from .models import PaneRecord

log = logging.getLogger(__name__)

# Config-driven, like the recorder. NOT under pane_logs/ (that tree is retention-swept and would
# delete engine state). Defaults to the package's own state/ dir, lazily created on first write.
_DEFAULT_DIR = Path(__file__).resolve().parent / "state"


def state_dir() -> Path:
    return Path(os.environ.get("OBSERVATORY_LOOP_ENGINE_DIR", str(_DEFAULT_DIR)))


def state_path() -> Path:
    return state_dir() / "state.json"


def load() -> dict[str, PaneRecord]:
    """Read state.json → {pane_id: PaneRecord}. Degrades to {} on missing/corrupt (like operator_settings)."""
    path = state_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("loop_engine: unreadable state.json (%s) — starting empty", exc)
        return {}
    panes = raw.get("panes") if isinstance(raw, dict) else None
    if not isinstance(panes, dict):
        return {}
    out: dict[str, PaneRecord] = {}
    for sid, rec in panes.items():
        if isinstance(rec, dict):
            try:
                out[str(sid)] = PaneRecord.from_dict({**rec, "pane_id": str(sid)})
            except Exception as exc:  # noqa: BLE001 — one bad record never blocks the rest
                log.warning("loop_engine: bad state record %s skipped (%s)", sid, exc)
    return out


def save(records: dict[str, PaneRecord], revision: int = 0) -> None:
    """Atomically rewrite state.json (tempfile + fsync + os.replace). Caller decides WHEN (dirty-flag)."""
    d = state_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("loop_engine: cannot create state dir %s (%s)", d, exc)
        return
    doc = {"panes": {sid: rec.to_dict() for sid, rec in records.items()}, "revision": int(revision)}
    try:
        fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".state.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            _atomic.replace(tmp, state_path())
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError as exc:
        log.warning("loop_engine: failed to write state.json (%s)", exc)

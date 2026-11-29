"""panel_error_antigravity.py — a one-slot "departure needs calibration" error, surfaced on the Crew Train page.

When a departure hits something a human must adjust — today: antigravity's ``/model`` picker could not
find the sealed model (its option labels drifted from the loadout, so the arrow-navigation never lands
on a match) — the engine records ONE calibration error here. The ``/train`` page reads it via
``/api/train/state`` and shows a small error window; the window hides when the slot is empty. The slot
is cleared at the start of the next departure (re-evaluated) and can be dismissed from the page.

Single-slot on purpose: the newest calibration issue is the one to fix; the run log keeps history.
Mirrors :mod:`conveyor_engine.status` — fixed package-dir file + env door + atomic write, never raises.

🛤 LANES: one slot PER LANE, so a clean departure on lane 2 never wipes lane 1's open error. Lane 1
keeps ``calibration_error.json``; lanes 2–3 use ``calibration_error.lane2.json`` / ``.lane3.json``
beside it (beside the env-door path too). Every record carries its ``lane``; :func:`read` with no
lane returns the NEWEST open error across all lanes (what the /train window shows, naming the lane).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from common import atomic as _atomic

from . import runs

_DEFAULT_FILE = Path(__file__).resolve().parent / "calibration_error.json"
_ENV_OVERRIDE = "OBSERVATORY_TRAIN_CALIBRATION_FILE"


_LANES = (1, 2, 3)


def path(lane: int = 1) -> Path:
    override = os.environ.get(_ENV_OVERRIDE)
    base = Path(override) if override else _DEFAULT_FILE
    if lane == 1:
        return base
    return base.with_name(f"{base.stem}.lane{int(lane)}{base.suffix}")


def _lane_for(lane, run_id: str) -> int:
    """The slot a record goes to: the given lane, else the run's lane (run.json), else 1."""
    if isinstance(lane, int) and lane in _LANES:
        return lane
    if run_id:
        try:
            return runs.run_lane(runs.read_run(run_id))
        except Exception:  # noqa: BLE001
            return 1
    return 1


def record(*, kind: str, detail: str, role: str = "", runtime: str = "",
           model: str = "", run_id: str = "", lane=None) -> dict:
    """Write the ONE current calibration error of a lane (overwrites any prior). Never raises out."""
    n = _lane_for(lane, run_id)
    data = {"kind": kind, "detail": detail, "role": role, "runtime": runtime,
            "model": model, "run_id": run_id, "lane": n, "at": runs._now_iso()}
    try:
        p = path(n)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _atomic.replace(tmp, p)
    except Exception:  # noqa: BLE001 — a convenience file, never load-bearing
        pass
    return data


def _read_one(n: int) -> Optional[dict]:
    try:
        data = json.loads(path(n).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(data, dict):
        data.setdefault("lane", n)
    return data


def read(lane=None) -> Optional[dict]:
    """The current calibration error of ``lane`` — or, with no lane, the NEWEST across every
    lane — or ``None`` if the slot(s) are clear."""
    if lane is not None:
        return _read_one(_lane_for(lane, ""))
    found = [d for d in (_read_one(n) for n in _LANES) if isinstance(d, dict)]
    if not found:
        return None
    return max(found, key=lambda d: str(d.get("at") or ""))


#: The kinds a recalibration is the remedy for — the switch surface the departure could not drive.
_CALIBRATION_KINDS = ("model_no_match", "setup_failed")


def clear_calibrated(runtime: str) -> None:
    """A successful, stored calibration of ``runtime`` resolved the "needs calibration" slots that
    named it — empty every lane's slot of a calibration kind for that runtime. Other runtimes' slots
    and other kinds (a failed pre-flight) are untouched; the next departure re-raises whatever is
    still wrong, so clearing is never a lie."""
    want = str(runtime or "").strip().lower()
    if not want:
        return
    for n in _LANES:
        e = _read_one(n)
        if (isinstance(e, dict) and e.get("kind") in _CALIBRATION_KINDS
                and str(e.get("runtime") or "").strip().lower() == want):
            clear(n)


def clear(lane=None) -> None:
    """Empty a lane's slot (a clean departure on it resolved it) — or, with no lane, every slot
    (the operator dismissed the window)."""
    for n in ((_lane_for(lane, ""),) if lane is not None else _LANES):
        try:
            path(n).unlink()
        except OSError:
            pass

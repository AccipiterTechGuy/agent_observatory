"""Atomic JSON config under XDG paths + migration.

Config:  ${XDG_CONFIG_HOME:-~/.config}/<APP_ID>/config.json
State:   ${XDG_STATE_HOME:-~/.local/state}/<APP_ID>/   (heads.log, instance lock, timing/)

Saves write a sibling tmp file + os.replace so a crash can never leave a
half-written config. Positions/visibility/identities persist here; the file is
the single source of truth for placement across restarts (card Deliverable A.4,
C "Persist settings atomically under a documented XDG application path").
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading

# The on-disk identity keeps the name the heads had before they moved into the Observatory
# (2026-10-25, see README "Moved into the Observatory"): the operator's settings, the timing
# journal and — the part that matters — the single-instance lock stay where they were, so an
# old installed copy and the repo package can never both run and both hold the microphone.
APP_ID = "desktop_head"
LOG_NAME = "heads.log"

DEFAULTS = {
    "version": 1,
    "observatory_base": "http://127.0.0.1:8131",
    "sidecar_base": "http://127.0.0.1:8178",
    "router_base": "http://127.0.0.1:8700",
    # per-lane: identity comes from the gallery assignment (cli / local_llm),
    # this block owns placement + visibility (card A.1/A.7: second head default OFF).
    "lanes": {
        "cli":       {"visible": True,  "x": -1, "y": -1, "size": 300, "w": 460, "h": 560},
        "local_llm": {"visible": False, "x": -1, "y": -1, "size": 300, "w": 460, "h": 560},
    },
    "motion": {
        "wander": True, "wander_px_s": 8.0,
        "dodge_radius": 150, "dodge_cooldown_s": 1.2, "dodge_speed_px_s": 480.0,
        "long_idle_s": 600,
    },
    "audio": {
        "input_device": "", "output_device": "",
        "vad_on_rms": 0.020, "silence_ms": 3000,
        # longest single hands-free message (s); past it the words so far are sent
        # and the channel keeps listening (Settings → Longest single message)
        "max_utterance_s": 300,
        "stt_engine": "", "tts_engine": "", "mute_all": False,
        # Card §2: a speaker/loopback MONITOR is never picked silently. The
        # operator has to opt in explicitly (isolated QA config / advanced
        # setup) for a deliberately-labelled test input, and the app keeps
        # saying "TEST INPUT" out loud while it is in use.
        "allow_test_input": False,
        # remembered friendly labels so the UI can say what was chosen even
        # while the device is unplugged
        "input_label": "", "output_label": "",
        # card A2: speak replies to turns the operator types in the selected
        # terminal; card E: send a finished sentence without the full pause
        "follow_terminal": True, "early_end": True,
    },
    # the second head's inference service (card §3): explicit, supported,
    # local-only. 'auto' prefers the installed router; never a cloud call.
    "local": {"backend": "auto", "model": "", "max_tokens": 512,
              "temperature": 0.6},
    "hotkeys": {
        "ptt": {"enabled": True, "accel": "<Ctrl><Alt>p", "target": "active"},
        "channel": {"enabled": False, "accel": "<Ctrl><Alt>v", "target": "active"},
    },
    # theme / background: heads/themes.py keys; custom_background: the
    # operator's uploaded image (store_custom_background), "" = none yet
    "ui": {"show_grab_handle_hint": True, "autostart": False, "head_scale": 1.0,
           "theme": "bridge", "background": "bridge", "custom_background": ""},
}

# what the Station's "📥 Image" picker accepts (GdkPixbuf has loaders for all four)
BACKGROUND_EXTS = (".png", ".jpg", ".jpeg", ".webp")


def config_dir() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, APP_ID)


def state_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, APP_ID)


def backgrounds_dir() -> str:
    """Operator-uploaded Station backgrounds: user data, never heads/assets."""
    return os.path.join(config_dir(), "backgrounds")


def config_path() -> str:
    return os.path.join(config_dir(), "config.json")


def log_path() -> str:
    return os.path.join(state_dir(), LOG_NAME)


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def store_custom_background(src_path: str) -> str:
    """Copy an operator-picked image to backgrounds_dir()/custom_bg<ext>
    atomically (sibling tmp + os.replace) and return its absolute path. One
    custom image is kept: an older one with another extension is removed.
    Raises ValueError for a missing file or an extension not in BACKGROUND_EXTS."""
    src = os.path.abspath(os.path.expanduser(src_path or ""))
    ext = os.path.splitext(src)[1].lower()
    if ext not in BACKGROUND_EXTS:
        raise ValueError(f"not a supported image ({', '.join(BACKGROUND_EXTS)}): {src}")
    if not os.path.isfile(src):
        raise ValueError(f"no such file: {src}")
    dst_dir = backgrounds_dir()
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, "custom_bg" + ext)
    fd, tmp = tempfile.mkstemp(dir=dst_dir, prefix=".custom_bg-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    for other in BACKGROUND_EXTS:
        old = os.path.join(dst_dir, "custom_bg" + other)
        if other != ext and os.path.exists(old):
            try:
                os.unlink(old)
            except OSError:
                pass
    return dst


class Config:
    """Load once, mutate in place, save atomically. Thread-safe saves."""

    def __init__(self, path: str | None = None):
        self.path = path or config_path()
        self._lock = threading.Lock()
        self.data = json.loads(json.dumps(DEFAULTS))  # deep copy
        self.load()

    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                stored = json.load(fh)
            if isinstance(stored, dict):
                self.data = _deep_merge(DEFAULTS, stored)
        except FileNotFoundError:
            pass  # first run -> defaults; written on first change
        except Exception:
            # Corrupt file: keep a backup, never brick the app over it.
            try:
                os.replace(self.path, self.path + ".corrupt")
            except OSError:
                pass

    def save(self) -> None:
        with self._lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), prefix=".cfg-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self.data, fh, indent=2, sort_keys=True)
                    fh.write("\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # convenience accessors -------------------------------------------------
    def lane(self, lane_id: str) -> dict:
        return self.data["lanes"].setdefault(
            lane_id, dict(DEFAULTS["lanes"]["cli"]))

    def __getitem__(self, k):
        return self.data[k]

    def get(self, k, default=None):
        return self.data.get(k, default)


def migrate_legacy_voice(dst: Config) -> list[str]:
    """Explicitly migrate browser localStorage voice preferences we can read off
    disk-side artifacts (best-effort; the browser store itself is origin-locked).
    Returns human-readable notes about what was/wasn't migrated (card C)."""
    notes = []
    # The authoritative non-browser copy of head+voice assignment is the gallery
    # API (/api/talk/heads, heads/*/head.json); placement/visibility are ours.
    notes.append("head/voice identity is read live from the gallery API; nothing to import")
    return notes

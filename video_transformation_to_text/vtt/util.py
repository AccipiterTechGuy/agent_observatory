"""Shared helpers + project paths."""
from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent   # project root (vtt/ lives under it)
OUTROOT = HERE / "output"


def log(msg: str) -> None:
    print(f"[vtt] {msg}", flush=True)


def is_url(s: str) -> bool:
    return s.startswith("http://") or s.startswith("https://")


def slugify(name: str, fallback: str = "item") -> str:
    name = re.sub(r"[^\w\s.-]", "", name, flags=re.UNICODE).strip()
    name = re.sub(r"[\s_]+", "_", name)
    name = name.strip("._-")[:80]
    return name or fallback


def _hms(seconds: float | None) -> tuple[int, int, float]:
    seconds = seconds or 0
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return h, m, s


def fmt_ts(seconds: float | None) -> str:
    h, m, s = _hms(seconds)
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def srt_ts(seconds: float | None) -> str:
    return fmt_ts(seconds).replace(".", ",")   # SRT uses comma for millis


def vtt_ts(seconds: float | None) -> str:
    return fmt_ts(seconds)                       # WebVTT uses dot for millis

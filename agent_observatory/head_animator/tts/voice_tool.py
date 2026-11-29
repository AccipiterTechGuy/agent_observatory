"""Manage the per-head voice reference clips that Chatterbox clones from.

THE CONTRACT (one folder per head, next to its GLB):

    heads/<slug>/voice/ref.wav     10-20 s of clean English speech, 24 kHz mono  [GITIGNORED]
    heads/<slug>/voice/voice.json  optional per-head defaults {model, exaggeration, ...}
    heads/<slug>/voice/SOURCE.txt  where ref.wav came from + its licence

Audio is NEVER committed. The operator drops a real seed per head:

    python voice_tool.py install --head lumencore --from ~/seeds/lumencore_elevenlabs.wav

Until the real ElevenLabs Voice Design seeds exist, `standin` fetches a PUBLIC-DOMAIN
LibriVox clip so the whole path can be proven end-to-end:

    python voice_tool.py standin --head lumencore

A stand-in is NOT the character's voice — it exists to prove text -> WAV -> Rhubarb works.
Every stand-in is stamped in SOURCE.txt and reported by `list` so nobody mistakes it for the
real thing.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

import soundfile as sf

HEADS_DIR = Path(__file__).resolve().parent.parent / "heads"

MIN_SECONDS, MAX_SECONDS = 10.0, 20.0
TARGET_SR = 24000

# A public-domain LibriVox recording (Public Domain Mark 1.0) — clean single-speaker English.
# Used ONLY as a stand-in seed; the operator replaces it with the real per-head voice.
STANDIN_URL = (
    "https://archive.org/download/heartofamystery_2005_librivox/"
    "heartofamystery_01_meade_64kb.mp3"
)
STANDIN_CREDIT = (
    "LibriVox — 'The Heart of a Mystery' (L.T. Meade), archive.org item "
    "heartofamystery_2005_librivox, Public Domain Mark 1.0. 16 s slice from 00:45."
)
STANDIN_SKIP_SECONDS, STANDIN_TAKE_SECONDS = 45, 16


def _ffmpeg(*args: str) -> None:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"ffmpeg failed: {proc.stderr.strip()}")


def _conform(src: Path, dst: Path) -> None:
    """Any input audio -> the reference contract: 24 kHz mono PCM-16 WAV."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    _ffmpeg("-i", str(src), "-ac", "1", "-ar", str(TARGET_SR), "-c:a", "pcm_s16le",
            "-y", str(dst))


def _describe(ref: Path) -> dict:
    info = sf.info(str(ref))
    return {
        "seconds": round(info.duration, 2),
        "sr": info.samplerate,
        "channels": info.channels,
        "subtype": info.subtype,
    }


def _check_duration(ref: Path, *, strict: bool) -> None:
    seconds = sf.info(str(ref)).duration
    if MIN_SECONDS <= seconds <= MAX_SECONDS:
        return
    msg = (f"ref is {seconds:.1f}s — the contract wants {MIN_SECONDS:.0f}-{MAX_SECONDS:.0f}s "
           f"of clean speech (Chatterbox clones worse outside that window)")
    if strict:
        raise SystemExit(f"REJECTED: {msg}\nTrim it, or pass --force to install anyway.")
    print(f"  WARNING: {msg}")


def _stamp(head_dir: Path, source: str, standin: bool) -> None:
    (head_dir / "SOURCE.txt").write_text(
        f"{'STAND-IN (NOT the character voice)' if standin else 'REAL SEED'}\n"
        f"installed: {date.today().isoformat()}\n"
        f"source:    {source}\n"
    )


def cmd_install(args: argparse.Namespace) -> None:
    src = Path(args.source).expanduser()
    if not src.is_file():
        raise SystemExit(f"no such file: {src}")
    ref = HEADS_DIR / args.head / "voice" / "ref.wav"
    if not (HEADS_DIR / args.head).is_dir():
        raise SystemExit(f"no head {args.head!r} in {HEADS_DIR}")
    _conform(src, ref)
    _check_duration(ref, strict=not args.force)
    _stamp(ref.parent, f"operator seed: {src}", standin=False)
    print(f"installed {ref}  {_describe(ref)}")


def cmd_standin(args: argparse.Namespace) -> None:
    head_dir = HEADS_DIR / args.head
    if not head_dir.is_dir():
        raise SystemExit(f"no head {args.head!r} in {HEADS_DIR}")
    ref = head_dir / "voice" / "ref.wav"
    if ref.is_file() and not args.force:
        raise SystemExit(f"{ref} already exists — pass --force to overwrite")

    with tempfile.TemporaryDirectory() as tmp:
        mp3 = Path(tmp) / "librivox.mp3"
        print(f"fetching public-domain stand-in clip ...")
        curl = subprocess.run(
            ["curl", "-sSL", "--max-time", "180", "-r", "0-3000000", "-o", str(mp3), STANDIN_URL],
            capture_output=True, text=True,
        )
        if curl.returncode != 0 or not mp3.is_file() or mp3.stat().st_size < 100_000:
            raise SystemExit(
                "could not fetch the stand-in clip (offline?). Install any clean 10-20s "
                "English WAV instead:  python voice_tool.py install --head "
                f"{args.head} --from <clip.wav>"
            )
        ref.parent.mkdir(parents=True, exist_ok=True)
        _ffmpeg("-ss", str(STANDIN_SKIP_SECONDS), "-t", str(STANDIN_TAKE_SECONDS), "-i", str(mp3),
                "-ac", "1", "-ar", str(TARGET_SR), "-c:a", "pcm_s16le", "-y", str(ref))

    _check_duration(ref, strict=False)
    _stamp(ref.parent, STANDIN_CREDIT, standin=True)
    print(f"installed STAND-IN {ref}  {_describe(ref)}")
    print(f"  source: {STANDIN_CREDIT}")
    print("  this is NOT the character's voice — replace it with the real seed:")
    print(f"    python voice_tool.py install --head {args.head} --from <seed.wav>")


def cmd_list(args: argparse.Namespace) -> None:
    for head in sorted(p for p in HEADS_DIR.iterdir() if p.is_dir()):
        ref = head / "voice" / "ref.wav"
        if not ref.is_file():
            print(f"{head.name:16} —  no voice reference (drop one at {ref.relative_to(HEADS_DIR)})")
            continue
        source = head / "voice" / "SOURCE.txt"
        kind = "?"
        if source.is_file():
            kind = "STAND-IN" if "STAND-IN" in source.read_text() else "real seed"
        cfg = head / "voice" / "voice.json"
        extra = f"  cfg={json.loads(cfg.read_text())}" if cfg.is_file() else ""
        print(f"{head.name:16} {kind:9} {_describe(ref)}{extra}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("install", help="install a real voice seed for a head")
    p.add_argument("--head", required=True)
    p.add_argument("--from", dest="source", required=True, help="any audio file (wav/mp3/flac/...)")
    p.add_argument("--force", action="store_true", help="accept a clip outside 10-20s")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("standin", help="install a public-domain STAND-IN clip (proves the path)")
    p.add_argument("--head", required=True)
    p.add_argument("--force", action="store_true", help="overwrite an existing ref.wav")
    p.set_defaults(func=cmd_standin)

    p = sub.add_parser("list", help="show every head's voice reference")
    p.set_defaults(func=cmd_list)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())

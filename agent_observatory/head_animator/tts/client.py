"""Generation client — text + head slug -> 24 kHz mono WAV, ready for Rhubarb.

    python client.py --head lumencore --text "Systems nominal." --out /tmp/line.wav
    python client.py --head lumencore --text "..." --model turbo --rhubarb

Talks to the running server (tts/start.sh). Always verifies what it wrote actually IS
24 kHz mono before claiming success — the rest of the pipeline depends on it.

--rhubarb runs the generated WAV straight through Rhubarb Lip Sync and prints the mouth
cues, which is the real proof that the TTS output drops into the avatar pipeline.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import requests
import soundfile as sf
from platform_support import rhubarb_lookup

SERVER = os.environ.get("CHATTERBOX_URL", "http://127.0.0.1:8095")
# Rhubarb Lip Sync (MIT) — OS/arch-aware: RHUBARB is None on a platform with no
# provisioned build, and RHUBARB_UNSUPPORTED then says so honestly (ledger #16).
RHUBARB, RHUBARB_UNSUPPORTED = rhubarb_lookup()

TARGET_SR = 24000


def synth(args: argparse.Namespace) -> tuple[Path, dict]:
    body: dict = {"text": args.text, "chunk": args.chunk}
    for key in ("voice", "model", "exaggeration", "cfg_weight", "temperature", "seed"):
        value = getattr(args, key, None)
        if value is not None:
            body[key] = value
    if args.ref:
        body["ref_path"] = str(Path(args.ref).resolve())

    try:
        resp = requests.post(f"{args.server}/tts", json=body, timeout=args.timeout)
    except requests.ConnectionError:
        raise SystemExit(
            f"no TTS server at {args.server} — start it with:  bash tts/start.sh"
        ) from None
    if resp.status_code != 200:
        raise SystemExit(f"server said {resp.status_code}: {resp.text[:400]}")

    out = Path(args.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(resp.content)

    meta = {k[2:]: v for k, v in resp.headers.items() if k.lower().startswith("x-")}

    # Verify the contract rather than trusting it.
    info = sf.info(str(out))
    if info.samplerate != TARGET_SR or info.channels != 1:
        raise SystemExit(
            f"CONTRACT VIOLATION: {out} is {info.samplerate} Hz / {info.channels} ch, "
            f"expected {TARGET_SR} Hz mono"
        )
    meta |= {"file": str(out), "verified_sr": info.samplerate,
             "verified_channels": info.channels, "verified_seconds": round(info.duration, 3)}
    return out, meta


def rhubarb(wav: Path, dialog: str | None) -> int:
    """Run the WAV through Rhubarb — the next stage of the avatar pipeline.

    On a platform/arch with no Rhubarb build this DEGRADES instead of dying: the WAV
    was already produced and verified, only the mouth cues are skipped — with the
    honest reason printed, never a path error for a file that could not exist.
    """
    if RHUBARB is None:
        print(RHUBARB_UNSUPPORTED, file=sys.stderr)
        return 0
    if not RHUBARB.is_file():
        raise SystemExit(f"rhubarb not found at {RHUBARB} (set RHUBARB_BIN, or run "
                         f"tts/install.sh to fetch it) — see tts/README.md")
    cmd = [str(RHUBARB), "-f", "json", "-r", "phonetic", str(wav)]
    if dialog:
        # Giving Rhubarb the text it is looking at makes the cues much more accurate.
        cmd = [str(RHUBARB), "-f", "json", str(wav), "--dialogFile", dialog]
    print(f"\n$ {' '.join(cmd)}")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(proc.stderr.strip()[:800], file=sys.stderr)
        raise SystemExit(f"rhubarb failed ({proc.returncode})")
    cues = json.loads(proc.stdout)["mouthCues"]
    print(f"rhubarb: {len(cues)} mouth cues over {cues[-1]['end']}s")
    for cue in cues[:8]:
        print(f"  {cue['start']:>6.2f} -> {cue['end']:>6.2f}  {cue['value']}")
    if len(cues) > 8:
        print(f"  ... {len(cues) - 8} more")
    return len(cues)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--text", required=True)
    p.add_argument("--head", dest="voice", help="head slug -> heads/<slug>/voice/ref.wav")
    p.add_argument("--ref", help="explicit reference clip (overrides --head)")
    p.add_argument("--model", choices=("original", "turbo"))
    p.add_argument("--out", default="out.wav")
    p.add_argument("--exaggeration", type=float)
    p.add_argument("--cfg-weight", dest="cfg_weight", type=float)
    p.add_argument("--temperature", type=float)
    p.add_argument("--seed", type=int, help="reproducible generation")
    p.add_argument("--chunk", action="store_true", help="split long text on sentence boundaries")
    p.add_argument("--rhubarb", action="store_true", help="run the WAV through Rhubarb lip sync")
    p.add_argument("--server", default=SERVER)
    p.add_argument("--timeout", type=float, default=300)
    args = p.parse_args()

    if not args.voice and not args.ref:
        raise SystemExit("give --head <slug> (or --ref <clip.wav>)")

    out, meta = synth(args)
    print(json.dumps(meta, indent=2))

    if args.rhubarb:
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write(args.text)
            dialog = fh.name
        try:
            rhubarb(out, dialog)
        finally:
            os.unlink(dialog)


if __name__ == "__main__":
    main()

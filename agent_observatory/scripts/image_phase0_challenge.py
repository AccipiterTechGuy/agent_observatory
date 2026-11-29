"""Phase-0 pixel challenge image for the image-turn adapter table.

Writes a PNG whose random code and coloured shape exist ONLY in the pixels — the file name is
random hex and the caption never names either — and prints the answer key as JSON so the probe
log can grade the CLI's reply. Usage:

    python3 scripts/image_phase0_challenge.py OUT_DIR [--stem NAME]

``--stem`` lets a probe test a path with a space or non-ASCII characters; it must not contain
the code (it is chosen before the code exists, so it cannot).
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys

from PIL import Image, ImageDraw, ImageFont

_ALPHABET = "ACDEFHJKLMNPRTUVWXY3479"     # no look-alikes (0/O, 1/I, 5/S, 8/B, 2/Z, 6/G)
_SHAPES = {
    "triangle": lambda d, c: d.polygon([(560, 330), (700, 330), (630, 210)], fill=c),
    "circle": lambda d, c: d.ellipse([560, 210, 690, 340], fill=c),
    "square": lambda d, c: d.rectangle([565, 215, 685, 335], fill=c),
}
_COLOURS = {"red": (220, 30, 30), "green": (20, 160, 40), "blue": (30, 70, 220),
            "orange": (245, 140, 0), "purple": (140, 40, 190)}


def make(out_dir: str, stem: str = "") -> dict:
    code = "".join(secrets.choice(_ALPHABET) for _ in range(6))
    shape = secrets.choice(sorted(_SHAPES))
    colour = secrets.choice(sorted(_COLOURS))
    img = Image.new("RGB", (760, 380), (250, 250, 245))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 96)
    draw.text((40, 60), code, fill=(10, 10, 10), font=font)
    _SHAPES[shape](draw, _COLOURS[colour])
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    name = (stem or secrets.token_hex(6)) + ".png"
    path = os.path.join(os.path.abspath(out_dir), name)
    img.save(path, "PNG")
    os.chmod(path, 0o600)
    return {"path": path, "code": code, "shape": shape, "colour": colour}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--stem", default="")
    args = ap.parse_args(argv)
    print(json.dumps(make(args.out_dir, args.stem), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

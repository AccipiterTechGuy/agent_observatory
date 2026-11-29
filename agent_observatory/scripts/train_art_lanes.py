#!/usr/bin/env python3
"""Rebuild the /train rail-yard lane photos: static/train_art/_source/*.jpg -> static/train_art/lanes/*.webp.

The /train lane columns show ONE photo each (ON RAILS = a station, IN PROGRESS = trains on the
line) with 1, 2 or 3 trains, matching the lane count. All six share one shape (the 1584x1248 shots'
1.27:1), so a photo is the same size whatever the lane count: the 1- and 2-train shots are used
WHOLE, and the wide 3-train shots lose only their outer edges (hall walls, platforms) — all three
trains stay in frame. Each file is pre-shrunk to 320px wide, so the trains' 1px glow lines stay
crisp instead of blurring into the dark.

  * station photos are brightened to the same mean luma (TARGET_LUMA), so the three lane counts
    look alike — the generator made the 1-train and 3-train halls darker than the 2-train one;
  * every photo gets a light UnsharpMask after the resize;
  * WebP quality 90.

Offline tool (needs Pillow): python3 scripts/train_art_lanes.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageEnhance, ImageFilter, ImageStat

ART = Path(__file__).resolve().parent.parent / "static" / "train_art"
SRC = ART / "_source"
OUT = ART / "lanes"
OBS = ART.parent / "observatory_art"

# Card trains: one colour per lane, from the three-train plate so the short rail
# under each nose stays in the crop. Streaks and the empty field are cut away.
TOP_H = 480
TOPS = {
    "top_1.webp": ("crew_train_blue_gold_purple_cutout.webp", (230, 60, 570, 1008)),
    "top_2.webp": ("crew_train_blue_gold_purple_cutout.webp", (724, 60, 1047, 1008)),
    "top_3.webp": ("crew_train_blue_gold_purple_cutout.webp", (1190, 60, 1540, 1008)),
}

TARGET_LUMA = 57.2

#: output name -> (source original, output width px, brighten to TARGET_LUMA?, crop box or None)
#: The 3-train crops keep all three trains and match the others' 1.27:1 shape.
LANES = {
    "station_1.webp": ("crew_train_station_blue.jpg", 320, True, None),
    "station_2.webp": ("crew_train_station_blue_gold.jpg", 320, True, None),
    "station_3.webp": ("crew_train_station_blue_gold_purple.jpg", 320, True, (482, 0, 1640, 912)),
    "travel_1.webp": ("crew_train_blue_travel.jpg", 320, False, None),
    "travel_2.webp": ("crew_train_blue_gold_travel_split.jpg", 320, False, None),
    "travel_3.webp": ("crew_train_blue_gold_purple_travel.jpg", 320, False, (246, 0, 1525, 1008)),
}


def build(name: str, source: str, width: int, brighten: bool, crop) -> Path:
    im = Image.open(SRC / source).convert("RGB")
    if crop:
        im = im.crop(crop)
    im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
    if brighten:
        luma = ImageStat.Stat(im.convert("L")).mean[0]
        im = ImageEnhance.Brightness(im).enhance(TARGET_LUMA / luma)
    im = im.filter(ImageFilter.UnsharpMask(radius=0.8, percent=70, threshold=2))
    dest = OUT / name
    im.save(dest, "WEBP", quality=90, method=6)
    return dest


def build_top(name: str, source: str, box: tuple) -> Path:
    im = Image.open(OBS / source).convert("RGBA")
    im = im.crop(box)
    nw = max(1, round(im.width * TOP_H / im.height))
    im = im.resize((nw, TOP_H), Image.LANCZOS)
    dest = OUT / name
    im.save(dest, "WEBP", quality=90, method=6)
    return dest


def main() -> int:
    OUT.mkdir(exist_ok=True)
    for name, (source, width, brighten, crop) in LANES.items():
        dest = build(name, source, width, brighten, crop)
        print(f"{dest.relative_to(ART.parent.parent)}  {width}px  <- _source/{source}")
    for name, (source, box) in TOPS.items():
        dest = build_top(name, source, box)
        print(f"{dest.relative_to(ART.parent.parent)}  {dest.stat().st_size}B  <- observatory_art/{source} {box}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

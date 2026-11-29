#!/usr/bin/env python3
"""Generate transparent 5-second hologram WebM clips from the existing sprites.

This is procedural motion, not AI image-to-video: it keeps the exact transparent
dashboard sprites and renders generated movement frames with float, glow,
scanlines, particles, small hand/HUD motion, success pulse, and shutdown fade
effects. Output goes to static/holo/anim/.
"""
from __future__ import annotations

import math
import random
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter


ROOT = Path(__file__).resolve().parents[1]
SPRITE_DIR = ROOT / "static" / "holo"
OUT_DIR = SPRITE_DIR / "anim"
FRAME_OUT_DIR = SPRITE_DIR / "frames"
BUILD_DIR = ROOT / ".tmp_holo_anim_frames"
SIZE = 480
FPS = 24
LOOP_FRAMES = 120      # 5.0s
ONESHOT_FRAMES = 120   # 5.0s
SHEET_COLS = 8
SHEET_ROWS = 8
SHEET_FRAMES = 60
SHEET_FPS = 12
# Optional source sprite sheet for the "working" clip. Kept INSIDE the repo (no
# Downloads/external path) so the project is self-contained; if it's absent the
# generator falls back to the in-tree static/holo/working.png sprite.
WORKING_SHEET = ROOT / "tools" / "assets" / "working_hologram_sprite_sheet_64frames.png"


def load_sprite(name: str) -> Image.Image:
    return Image.open(SPRITE_DIR / f"{name}.png").convert("RGBA").resize((SIZE, SIZE), Image.LANCZOS)


def scale_alpha(img: Image.Image, factor: float) -> Image.Image:
    out = img.copy()
    r, g, b, a = out.split()
    a = a.point(lambda p: max(0, min(255, int(p * factor))))
    out.putalpha(a)
    return out


def key_dark_sheet_background(img: Image.Image) -> Image.Image:
    """Convert a dark-background sheet cell into a transparent sprite frame."""
    rgba = img.convert("RGBA")
    keyed = []
    for r, g, b, a in rgba.getdata():
        mx = max(r, g, b)
        blue_signal = max(0, b - max(r, g))
        cyan_signal = max(0, min(g, b) - r)
        alpha = max(0, min(255, int((mx - 18) * 4.7)))
        if blue_signal > 12 or cyan_signal > 16:
            alpha = max(alpha, min(255, int((max(g, b) - 14) * 5.2)))
        if mx < 28 and blue_signal < 16:
            alpha = 0
        if mx < 45:
            alpha = min(alpha, 115)
        keyed.append((r, g, b, min(a, alpha)))
    rgba.putdata(keyed)
    return rgba.filter(ImageFilter.UnsharpMask(radius=1.0, percent=90, threshold=3))


def brightness(img: Image.Image, factor: float) -> Image.Image:
    r, g, b, a = img.split()
    rgb = Image.merge("RGB", (r, g, b))
    rgb = ImageEnhance.Brightness(rgb).enhance(factor).convert("RGBA")
    rgb.putalpha(a)
    return rgb


def place_sprite(sprite: Image.Image, y: float = 0.0, scale: float = 1.0, opacity: float = 1.0,
                 bright: float = 1.0, x: float = 0.0) -> tuple[Image.Image, Image.Image]:
    img = brightness(sprite, bright)
    if opacity != 1.0:
        img = scale_alpha(img, opacity)
    if scale != 1.0:
        side = max(1, int(SIZE * scale))
        img = img.resize((side, side), Image.LANCZOS)
    layer = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    left = int(round((SIZE - img.width) / 2 + x))
    top = int(round((SIZE - img.height) / 2 + y))
    layer.alpha_composite(img, (left, top))
    return layer, layer.getchannel("A")


def move_patch(layer: Image.Image, box: tuple[int, int, int, int], dx: float = 0.0, dy: float = 0.0,
               angle: float = 0.0, opacity: float = 1.0, erase: float = 0.62) -> Image.Image:
    """Move a local sprite patch while leaving a faint hologram trail behind.

    This avoids inventing new art: the moving parts are cropped from the source
    sprite, partially dimmed in-place, and re-composited a few pixels away.
    """
    out = layer.copy()
    x0, y0, x1, y1 = box
    src_patch = layer.crop(box)
    if erase > 0:
        base_region = out.crop(box)
        r, g, b, a = base_region.split()
        a = a.point(lambda p: int(p * max(0.0, min(1.0, 1.0 - erase))))
        base_region.putalpha(a)
        out.paste(base_region, box)
    patch = scale_alpha(src_patch, opacity)
    if angle:
        patch = patch.rotate(angle, resample=Image.BICUBIC, expand=True)
    left = int(round(x0 + dx - (patch.width - (x1 - x0)) / 2))
    top = int(round(y0 + dy - (patch.height - (y1 - y0)) / 2))
    out.alpha_composite(patch, (left, top))
    return out


def glow_from_mask(mask: Image.Image, color=(46, 185, 255), strength=0.55, blur=11) -> Image.Image:
    alpha = mask.filter(ImageFilter.GaussianBlur(blur))
    alpha = alpha.point(lambda p: max(0, min(255, int(p * strength))))
    return Image.merge("RGBA", (
        Image.new("L", (SIZE, SIZE), color[0]),
        Image.new("L", (SIZE, SIZE), color[1]),
        Image.new("L", (SIZE, SIZE), color[2]),
        alpha,
    ))


def masked_overlay(overlay: Image.Image, mask: Image.Image, amount: float = 1.0) -> Image.Image:
    r, g, b, a = overlay.split()
    alpha = Image.eval(a, lambda p: int(p * amount))
    alpha = Image.composite(alpha, Image.new("L", (SIZE, SIZE), 0), mask)
    return Image.merge("RGBA", (r, g, b, alpha))


def add_scanlines(frame: Image.Image, mask: Image.Image, phase: float, strength: float = 0.42) -> None:
    overlay = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    offset = int((phase * 34) % 12)
    for y in range(-12 + offset, SIZE + 12, 12):
        d.line([(0, y), (SIZE, y)], fill=(138, 232, 255, int(28 * strength)), width=1)
    sweep_y = int((phase * (SIZE + 80)) - 40)
    d.rectangle([0, sweep_y, SIZE, sweep_y + 7], fill=(150, 230, 255, int(38 * strength)))
    frame.alpha_composite(masked_overlay(overlay, mask))


def particle_specs(count: int, seed: int) -> list[tuple[float, float, float, float]]:
    rng = random.Random(seed)
    return [(rng.uniform(110, 370), rng.uniform(305, 465), rng.uniform(0.45, 1.7), rng.random())
            for _ in range(count)]


PARTICLES = {
    "idle": particle_specs(26, 1),
    "waiting": particle_specs(34, 2),
    "working": particle_specs(46, 3),
    "longidle": particle_specs(12, 4),
    "finished": particle_specs(44, 5),
    "exited": particle_specs(36, 6),
}


def add_particles(frame: Image.Image, phase: float, state: str, alpha_scale: float = 1.0) -> None:
    d = ImageDraw.Draw(frame)
    for x, y0, r, off in PARTICLES[state]:
        p = (phase + off) % 1.0
        y = y0 - p * 155
        wobble = math.sin((p + off) * math.tau) * 7
        a = int((1.0 - p) * 120 * alpha_scale)
        if a <= 0:
            continue
        d.ellipse([x + wobble - r, y - r, x + wobble + r, y + r], fill=(70, 218, 255, a))


def add_ring_arc(frame: Image.Image, phase: float, alpha: int = 70, color=(65, 220, 255)) -> None:
    d = ImageDraw.Draw(frame)
    box = [132, 359, 348, 421]
    start = int(phase * 360)
    d.arc(box, start=start, end=start + 86, fill=(*color, alpha), width=2)
    d.arc([118, 348, 362, 430], start=start + 150, end=start + 220, fill=(*color, max(25, alpha // 2)), width=1)


def add_working_hud(frame: Image.Image, phase: float) -> None:
    d = ImageDraw.Draw(frame)
    pulse = 0.55 + 0.45 * math.sin(phase * math.tau * 3)
    a = int(85 + 70 * pulse)
    # Subtle HUD flicker in the existing screen area.
    d.arc([218, 235, 315, 332], start=int(phase * 360), end=int(phase * 360) + 95,
          fill=(105, 236, 255, a), width=2)
    points = []
    for i in range(9):
        x = 225 + i * 18
        y = 325 - math.sin((phase + i / 9) * math.tau) * 10 - i * 1.3
        points.append((x, y))
    d.line(points, fill=(111, 230, 255, a), width=2)
    for i, h in enumerate([26, 38, 18, 52, 34, 46, 60]):
        x = 336 + i * 7
        flick = 0.55 + 0.45 * math.sin((phase * 4 + i * 0.23) * math.tau)
        d.rectangle([x, 315 - h * flick, x + 3, 315], fill=(96, 230, 255, int(105 * flick)))


def add_core_pulse(frame: Image.Image, phase: float, y_offset: float = 0.0,
                   color=(72, 224, 255), strength: float = 1.0) -> None:
    d = ImageDraw.Draw(frame)
    pulse = 0.5 + 0.5 * math.sin(phase * math.tau * 1.4)
    cx, cy = 240, 235 + y_offset
    for r, alpha in [(31, 34), (21, 52), (11, 110)]:
        rr = r + pulse * 5
        d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr],
                  outline=(*color, int(alpha * strength)), width=2)
    d.ellipse([cx - 6, cy - 6, cx + 6, cy + 6], fill=(*color, int(125 * strength + 65 * pulse * strength)))


def add_blink(frame: Image.Image, phase: float, y_offset: float = 0.0) -> None:
    # One slow blink per 5s loop.
    dist = abs(((phase - 0.63 + 0.5) % 1.0) - 0.5)
    blink = max(0.0, 1.0 - dist / 0.045)
    if blink <= 0:
        return
    d = ImageDraw.Draw(frame)
    alpha = int(205 * blink)
    h = 18 * blink
    for cx in (218, 282):
        d.rounded_rectangle([cx - 17, 188 + y_offset - h, cx + 17, 188 + y_offset + h],
                            radius=9, fill=(3, 13, 26, alpha))
        d.line([cx - 12, 188 + y_offset, cx + 12, 188 + y_offset],
               fill=(93, 231, 255, int(135 * blink)), width=2)


def add_glitch(frame: Image.Image, mask: Image.Image, phase: float, strength: float, seed: int) -> None:
    if strength <= 0:
        return
    rng = random.Random(seed)
    src = frame.copy()
    for _ in range(int(2 + 5 * strength)):
        y = rng.randrange(90, 365)
        h = rng.randrange(2, 8)
        dx = rng.randrange(-9, 10)
        band = src.crop((0, y, SIZE, min(SIZE, y + h)))
        band_mask = mask.crop((0, y, SIZE, min(SIZE, y + h)))
        shifted = Image.new("RGBA", band.size, (0, 0, 0, 0))
        shifted.alpha_composite(band, (dx, 0))
        frame.paste(shifted, (0, y), band_mask)


def add_finished_sparkles(frame: Image.Image, phase: float, progress: float) -> None:
    d = ImageDraw.Draw(frame)
    rng = random.Random(42)
    intensity = math.sin(min(1.0, progress) * math.pi)
    for _ in range(18):
        x = rng.uniform(150, 330)
        y = rng.uniform(45, 145)
        tw = 0.5 + 0.5 * math.sin((phase * 3 + rng.random()) * math.tau)
        a = int(155 * tw * (0.35 + 0.65 * intensity))
        r = rng.uniform(1.5, 4.5)
        d.line([x - r, y, x + r, y], fill=(83, 255, 143, a), width=1)
        d.line([x, y - r, x, y + r], fill=(83, 255, 143, a), width=1)


def frame_for(state: str, sprite: Image.Image, i: int, n: int) -> Image.Image:
    phase = i / n
    frame = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))

    if state == "idle":
        y = -12 * math.sin(phase * math.tau)
        sway = math.sin(phase * math.tau * 1.1)
        bright = 1.0 + 0.13 * math.sin(phase * math.tau)
        robot, mask = place_sprite(sprite, y=y, bright=bright)
        robot = move_patch(robot, (137, 210, 214, 332), dx=-2.0 * sway, dy=2.0 * sway, angle=-1.8 * sway, opacity=0.88, erase=0.35)
        robot = move_patch(robot, (285, 210, 352, 334), dx=2.0 * sway, dy=-1.8 * sway, angle=1.8 * sway, opacity=0.88, erase=0.35)
        mask = robot.getchannel("A")
        frame.alpha_composite(glow_from_mask(mask, strength=0.43 + 0.12 * math.sin(phase * math.tau), blur=13))
        frame.alpha_composite(robot)
        add_core_pulse(frame, phase, y, strength=0.82)
        add_blink(frame, phase, y)
        add_ring_arc(frame, phase, alpha=78)
        add_particles(frame, phase, "idle", 0.9)
        add_scanlines(frame, mask, phase, 0.34)

    elif state == "waiting":
        y = -11 * math.sin(phase * math.tau)
        hand = math.sin(phase * math.tau * 1.35)
        bright = 1.0 + 0.14 * math.sin(phase * math.tau * 1.5)
        robot, mask = place_sprite(sprite, y=y, bright=bright)
        robot = move_patch(robot, (286, 128, 391, 288), dx=3.0 * hand, dy=-5.0 * abs(hand), angle=3.5 * hand, opacity=0.94, erase=0.46)
        robot = move_patch(robot, (314, 55, 397, 170), dx=2.0 * math.sin(phase * math.tau * 1.7), dy=-6.0 * math.sin(phase * math.tau), opacity=0.96, erase=0.38)
        mask = robot.getchannel("A")
        frame.alpha_composite(glow_from_mask(mask, strength=0.48 + 0.18 * math.sin(phase * math.tau), blur=12))
        frame.alpha_composite(robot)
        add_core_pulse(frame, phase, y, strength=0.92)
        add_blink(frame, (phase + 0.18) % 1.0, y)
        add_ring_arc(frame, phase * 0.75, alpha=90)
        add_particles(frame, phase, "waiting", 1.0)
        add_scanlines(frame, mask, phase, 0.38)

    elif state == "working":
        y = -9 * math.sin(phase * math.tau * 1.15)
        tap = (0.5 - 0.5 * math.cos(phase * math.tau * 4.0)) ** 1.7
        bright = 1.04 + 0.14 * math.sin(phase * math.tau * 2)
        robot, mask = place_sprite(sprite, y=y, bright=bright)
        robot = move_patch(robot, (254, 122, 425, 262), dx=-4.0 * tap, dy=8.0 * tap, angle=-4.5 * tap, opacity=0.96, erase=0.55)
        robot = move_patch(robot, (204, 235, 439, 384), dx=1.3 * math.sin(phase * math.tau * 2.0), dy=1.0 * math.sin(phase * math.tau * 3.0), opacity=0.96, erase=0.18)
        mask = robot.getchannel("A")
        frame.alpha_composite(glow_from_mask(mask, strength=0.58, blur=10))
        frame.alpha_composite(robot)
        add_working_hud(frame, phase)
        add_core_pulse(frame, phase, y + 42, strength=0.7)
        add_ring_arc(frame, phase * 1.25, alpha=104)
        add_particles(frame, phase, "working", 1.15)
        add_scanlines(frame, mask, phase, 0.68)

    elif state == "longidle":
        flicker = 0.50 + 0.08 * math.sin(phase * math.tau * 3) + 0.04 * math.sin(phase * math.tau * 11)
        y = -5 * math.sin(phase * math.tau)
        robot, mask = place_sprite(sprite, y=y, opacity=flicker, bright=0.62)
        frame.alpha_composite(glow_from_mask(mask, strength=0.16, blur=14))
        frame.alpha_composite(robot)
        add_core_pulse(frame, phase, y, strength=0.28)
        add_ring_arc(frame, phase * 0.35, alpha=36)
        add_particles(frame, phase, "longidle", 0.4)
        add_scanlines(frame, mask, phase, 0.24)
        add_glitch(frame, mask, phase, 0.30, 1000 + i)

    elif state == "finished":
        progress = i / max(1, n - 1)
        pulse = math.sin(min(1.0, progress) * math.pi)
        cheer = math.sin(phase * math.tau * 1.15)
        y = -10 * math.sin(phase * math.tau)
        scale = 1.0 + 0.055 * pulse
        robot, mask = place_sprite(sprite, y=y, scale=scale, bright=1.0 + 0.25 * pulse)
        robot = move_patch(robot, (102, 132, 226, 278), dx=-4.0 * cheer, dy=-5.0 * pulse, angle=-3.0 * cheer, opacity=0.94, erase=0.36)
        robot = move_patch(robot, (278, 132, 410, 278), dx=4.0 * cheer, dy=-5.0 * pulse, angle=3.0 * cheer, opacity=0.94, erase=0.36)
        robot = move_patch(robot, (152, 16, 332, 150), dx=0.0, dy=-7.0 * pulse, opacity=1.0, erase=0.32)
        mask = robot.getchannel("A")
        frame.alpha_composite(glow_from_mask(mask, color=(70, 255, 135), strength=0.44 + 0.40 * pulse, blur=12))
        frame.alpha_composite(robot)
        add_core_pulse(frame, phase, y, color=(84, 255, 145), strength=1.0)
        add_finished_sparkles(frame, phase, progress)
        add_ring_arc(frame, phase, alpha=int(70 + 55 * pulse), color=(70, 255, 135))
        add_particles(frame, phase, "finished", 0.8)
        add_scanlines(frame, mask, phase, 0.28)

    elif state == "exited":
        progress = i / max(1, n - 1)
        fade = max(0.03, 1.0 - progress ** 1.35)
        y = -12 * progress - 3 * math.sin(phase * math.tau)
        robot, mask = place_sprite(sprite, y=y, opacity=fade, bright=0.82 - 0.55 * progress)
        frame.alpha_composite(glow_from_mask(mask, strength=0.25 * fade, blur=11))
        frame.alpha_composite(robot)
        add_core_pulse(frame, phase, y, strength=0.45 * fade)
        add_ring_arc(frame, phase, alpha=int(62 * fade))
        add_particles(frame, phase, "exited", fade)
        add_scanlines(frame, mask, phase, 0.28 + 0.4 * progress)
        add_glitch(frame, mask, phase, 0.65 * progress, 2000 + i)
    else:
        raise ValueError(state)

    return frame


def encode_webm(frames_dir: Path, out_path: Path, fps: int = FPS) -> None:
    cmd = [
        "ffmpeg", "-y",
        "-framerate", str(fps),
        "-i", str(frames_dir / "%04d.png"),
        "-an",
        "-c:v", "libvpx-vp9",
        "-pix_fmt", "yuva420p",
        "-auto-alt-ref", "0",
        "-b:v", "0",
        "-crf", "34",
        str(out_path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def render_state(state: str, sprite_name: str, frames: int) -> Path:
    sprite = load_sprite(sprite_name)
    frames_dir = BUILD_DIR / state
    if frames_dir.exists():
        shutil.rmtree(frames_dir)
    frames_dir.mkdir(parents=True)
    for i in range(frames):
        frame_for(state, sprite, i, frames).save(frames_dir / f"{i:04d}.png")
    out_path = OUT_DIR / f"{state}.webm"
    encode_webm(frames_dir, out_path)
    return out_path


def render_working_sheet(sheet_path: Path) -> Path:
    sheet = Image.open(sheet_path).convert("RGB")
    cell_w = sheet.width // SHEET_COLS
    cell_h = sheet.height // SHEET_ROWS
    build_frames = BUILD_DIR / "working"
    export_frames = FRAME_OUT_DIR / "working"
    for path in (build_frames, export_frames):
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True)
    for i in range(SHEET_FRAMES):
        row, col = divmod(i, SHEET_COLS)
        cell = sheet.crop((col * cell_w, row * cell_h, (col + 1) * cell_w, (row + 1) * cell_h))
        frame = key_dark_sheet_background(cell).resize((SIZE, SIZE), Image.LANCZOS)
        frame.save(build_frames / f"{i:04d}.png")
        frame.save(export_frames / f"{i:04d}.png")
    out_path = OUT_DIR / "working.webm"
    encode_webm(build_frames, out_path, fps=SHEET_FPS)
    return out_path


def main() -> None:
    if not shutil.which("ffmpeg"):
        raise SystemExit("ffmpeg not found")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    FRAME_OUT_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    states = [
        ("working", "working", LOOP_FRAMES),
        ("waiting", "waiting", LOOP_FRAMES),
        ("idle", "idle", LOOP_FRAMES),
        ("longidle", "idle", LOOP_FRAMES),
        ("finished", "finished", ONESHOT_FRAMES),
        ("exited", "idle", ONESHOT_FRAMES),
    ]
    outputs = []
    for state, sprite, frames in states:
        if state == "working" and WORKING_SHEET.exists():
            out = render_working_sheet(WORKING_SHEET)
        else:
            out = render_state(state, sprite, frames)
        outputs.append(out)
        print(f"{state}: {out.relative_to(ROOT)}")
    shutil.rmtree(BUILD_DIR, ignore_errors=True)
    print(f"generated {len(outputs)} clips at {OUT_DIR}")


if __name__ == "__main__":
    main()

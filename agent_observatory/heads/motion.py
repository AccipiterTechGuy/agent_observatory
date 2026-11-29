"""Pure geometry/motion helpers for floating overlays.

Dodge/shoo semantics follow the proven desktop pet (/home/user/prototype_a
motion.py, 2026): flee the cursor with a cooldown, clamp to the work area, and
remember nothing exotic — but the math here is self-contained and unit-testable
(no GTK imports) so it can run in CI.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0

    def contains(self, px: float, py: float, pad: float = 0.0) -> bool:
        return (self.x - pad <= px <= self.x + self.w + pad and
                self.y - pad <= py <= self.y + self.h + pad)


def union_contains(rects, px, py, pad=0.0) -> bool:
    return any(r.contains(px, py, pad) for r in rects)


def wander_allowed(now: float, last_activity: float, enabled: bool,
                   dragging: bool, over_controls: bool, menu_open: bool,
                   ptt_held: bool, suppress_until: float,
                   idle_after_s: float = 12.0) -> bool:
    """Whether idle drift may move the overlay without disrupting controls."""
    return bool(enabled and not dragging and not over_controls and not menu_open
                and not ptt_held and now >= suppress_until
                and now - last_activity > idle_after_s)


def clamp_into(x: int, y: int, w: int, h: int, area: Rect) -> tuple[int, int]:
    """Clamp a window of size w*h so it stays fully inside the work area.
    If the window is bigger than the area, pin to the area's top-left."""
    nx = max(area.x, min(x, area.x + area.w - w)) if w <= area.w else area.x
    ny = max(area.y, min(y, area.y + area.h - h)) if h <= area.h else area.y
    return nx, ny


def nearest_area(pos: Rect, areas: list[Rect]) -> Rect:
    """Work area whose rectangle is nearest to the window (handles a window
    caught between a removed monitor)."""
    def d(a: Rect) -> float:
        dx = max(a.x - pos.cx, 0, pos.cx - (a.x + a.w))
        dy = max(a.y - pos.cy, 0, pos.cy - (a.y + a.h))
        return dx * dx + dy * dy
    return min(areas, key=d) if areas else Rect(pos.x, pos.y, 100000, 100000)


def dodge_step(pos: Rect, cursor: tuple[float, float] | None, now: float,
               area: Rect, cfg: dict, dragging: bool, over_controls: bool,
               suppress_until: float) -> tuple[int, int] | None:
    """Decide an escape move for the head, or None for no move.

    Rules (card A.3/A.4):
      * while dragging or while the pointer is inside the control cluster the
        head NEVER evades (that is what makes the handle/buttons reachable);
      * a fast cursor entering the dodge radius makes the head flee to a point
        away from the cursor, still inside the work area;
      * cooldown prevents chase loops; the flee target is re-rolled so the
        head doesn't just sit at the same corner forever.
    """
    if cursor is None or dragging or over_controls:
        return None
    if now < suppress_until:
        return None
    last = cfg.get("_last_dodge_t", 0.0)
    if now - last < float(cfg.get("dodge_cooldown_s", 1.2)):
        return None
    dx, dy = cursor[0] - pos.cx, cursor[1] - pos.cy
    dist = math.hypot(dx, dy)
    radius = float(cfg.get("dodge_radius", 150))
    if dist > radius or dist < 1:
        return None
    # Only flee from *approaching* motion (velocity tracked by the caller in cfg).
    vx, vy = cfg.get("_cursor_v", (0.0, 0.0))
    closing = (dx * -vx + dy * -vy)  # positive when cursor moves toward head
    if closing < 120.0:              # px^2/s scale — a slow hover does not spook it
        return None
    # flee direction = away from cursor, plus a little away from the nearest edge
    inv = 1.0 / max(dist, 1.0)
    ux, uy = dx * inv, dy * inv
    step = float(cfg.get("dodge_speed_px_s", 480))
    # When the head is close to an edge, bias the flee direction away from that
    # edge so it doesn't immediately pin itself into a corner.
    left, right = pos.cx - area.x, area.x + area.w - pos.cx
    top, bottom = pos.cy - area.y, area.y + area.h - pos.cy
    if min(left, right) < pos.w:      # horizontally near an edge
        ux += 0.9 if left < right else -0.9
    if min(top, bottom) < pos.h:
        uy += 0.9 if top < bottom else -0.9
    n = math.hypot(ux, uy) or 1.0
    tx, ty = pos.x + ux / n * step, pos.y + uy / n * step
    cx, cy = clamp_into(int(tx), int(ty), pos.w, pos.h, area)
    if (cx, cy) == (pos.x, pos.y):
        # pinned against a corner: try straight up/side away from cursor
        alt = (pos.x, pos.y + (step if uy >= 0 else -step))
        cx, cy = clamp_into(int(alt[0]), int(alt[1]), pos.w, pos.h, area)
    if (cx, cy) == (pos.x, pos.y):
        return None
    cfg["_last_dodge_t"] = now
    return cx, cy


def wander_step(pos: Rect, now: float, dt: float, area: Rect,
                cfg: dict, state: dict, enabled: bool) -> tuple[int, int] | None:
    """Gentle idle drift (the pet's 12 px/s wander, slowed). Returns a target
    top-left, animated by the caller toward it; picks a new waypoint when done."""
    if not enabled:
        return None
    tx, ty = state.get("target", (pos.x, pos.y))
    if abs(pos.x - tx) < 2 and abs(pos.y - ty) < 2:
        if now < state.get("next_change_t", 0.0):
            return None
        state["next_change_t"] = now + 4.0 + (hash(str(now)) % 5000) / 1000.0
        import random
        tx = random.randint(area.x + 10, max(area.x + 11, area.x + area.w - pos.w - 10))
        ty = random.randint(area.y + 10, max(area.y + 11, area.y + area.h - pos.h - 10))
        state["target"] = (tx, ty)
        return None
    return None  # caller interpolates toward state['target'] at wander_px_s

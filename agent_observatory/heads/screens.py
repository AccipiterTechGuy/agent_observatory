"""X11/GNOME-safe work-area discovery for overlays.

Uses GDK monitor geometry (works on Cinnamon/muffin). Falls back to the root
window size. Areas exclude panels when the WM advertises them (GTK's
get_monitor_workarea).
"""
from __future__ import annotations

from .motion import Rect

_panel_settings = None
_panel_schema_checked = False


def panel_edges(enabled, heights) -> dict[int, list[tuple[str, int]]]:
    """Parse Cinnamon's read-only panel geometry, including auto-hidden panels."""
    sizes = {}
    for raw in heights:
        try:
            ident, size = raw.split(":", 1)
            if int(size) > 0:
                sizes[ident] = int(size)
        except (ValueError, TypeError):
            continue
    result = {}
    for raw in enabled:
        try:
            ident, monitor, edge = raw.split(":")
            index = int(monitor)
            if index >= 0 and edge in ("top", "bottom", "left", "right") and ident in sizes:
                result.setdefault(index, []).append((edge, sizes[ident]))
        except (ValueError, TypeError):
            continue
    return result


def reserve_panels(area: Rect, geometry: Rect, edges) -> Rect:
    """Intersect WM work area with panel edges; never subtract a strut twice."""
    left, top = area.x, area.y
    right, bottom = area.x + area.w, area.y + area.h
    for edge, size in edges:
        if edge == "bottom": bottom = min(bottom, geometry.y + geometry.h - size)
        elif edge == "top": top = max(top, geometry.y + size)
        elif edge == "left": left = max(left, geometry.x + size)
        elif edge == "right": right = min(right, geometry.x + geometry.w - size)
    if right <= left or bottom <= top:
        return area
    return Rect(left, top, right - left, bottom - top)


def _cinnamon_panels():
    """No writes. An auto-hidden panel can cover a control when approached even
    though Muffin advertises the whole screen as usable. Keep controls outside
    its configured thickness, while other desktops retain their WM work area.
    """
    global _panel_settings, _panel_schema_checked
    try:
        if not _panel_schema_checked:
            from gi.repository import Gio
            source = Gio.SettingsSchemaSource.get_default()
            schema = source.lookup("org.cinnamon", True) if source else None
            if schema is not None:
                _panel_settings = Gio.Settings.new_full(schema, None, None)
            _panel_schema_checked = True
        if _panel_settings is not None:
            return panel_edges(_panel_settings.get_strv("panels-enabled"),
                               _panel_settings.get_strv("panels-height"))
    except Exception:
        pass
    return {}


def work_areas(display) -> list[Rect]:
    out: list[Rect] = []
    display = display or None
    if display is None:
        return out
    panels = _cinnamon_panels()
    for mon in range(display.get_n_monitors()):
        m = display.get_monitor(mon)
        if m is None:
            continue
        r = m.get_workarea()
        if r and r.width > 0 and r.height > 0:
            area = Rect(r.x, r.y, r.width, r.height)
            if panels.get(mon):
                g = m.get_geometry()
                area = reserve_panels(area, Rect(g.x, g.y, g.width, g.height),
                                      panels[mon])
            out.append(area)
    if not out:
        root = display.get_default_screen().get_root_window()
        g = root.get_geometry()
        out.append(Rect(0, 0, g.width, g.height))
    return out


def area_at(areas: list[Rect], cx: float, cy: float) -> Rect:
    for a in areas:
        if a.contains(cx, cy):
            return a
    from .motion import nearest_area
    return nearest_area(Rect(int(cx), int(cy), 1, 1), areas) if areas else Rect(0, 0, 100000, 100000)

"""Station appearance: chat templates and scene backgrounds (operator
2026-10-23: "add a few theme selectors … ensure that background can be
swapped"; 2026-10-28: six chat templates, five scenes + a custom image).

Pure data + CSS builders (no GTK import, no file writes), shared by the two
places that paint the Station:

  station_head.station_css()  GTK CSS: scene background + template overrides
  station_chat.page_html()    the chat page: <body class="theme-…">

A chat template re-colours BOTH lanes (coding agent and local LLM) alike; no
lane keeps a hard-coded accent once a template is chosen. Template and
background names describe the look, never a head identity. Settings →
Appearance and the header's Template / BG combos store `ui.theme` /
`ui.background`; `ui.custom_background` is the operator's uploaded image
(config.store_custom_background, under the XDG config dir — never assets/).

To add a template, update THEMES, _PALETTES, and station_chat.PAGE. To add a
background, add an entry in BACKGROUNDS and place any image in heads/assets.
"""
from __future__ import annotations

import os

DEFAULT_THEME = "bridge"
DEFAULT_BACKGROUND = "bridge"

# label: the compact header combo; full_label: Settings → Appearance
THEMES = {
    "bridge":  {"label": "Bridge",  "full_label": "Bridge (Slate & Telemetry Cyan)"},
    "solar":   {"label": "Solar",   "full_label": "Solar (Burnished Bronze & Amber-Gold)"},
    "glacier": {"label": "Glacier", "full_label": "Glacier (Arctic Porcelain & Ice-Cyan)"},
    "orchid":  {"label": "Orchid",  "full_label": "Orchid (Rose-Copper & Neon Amethyst)"},
    "citadel": {"label": "Citadel", "full_label": "Citadel (Tokyo Night Monospace)"},
    "sanctum": {"label": "Sanctum", "full_label": "Sanctum (Bioluminescent Jade & Gold)"},
}

# image: a file in heads/assets, "@custom" for ui.custom_background, or empty for a gradient
# veil: the gradient laid over it (the whole background when the file is missing)
CUSTOM_IMAGE = "@custom"
BACKGROUNDS = {
    "bridge": {
        "label": "Bridge",
        "full_label": "Bridge (Command Center)",
        "image": "bg_command_center.jpg",
        "veil": "linear-gradient(rgba(8,12,20,0.22), rgba(8,12,20,0.70))",
    },
    "sanctum": {
        "label": "Sanctum",
        "full_label": "Sanctum (Solar Astrolabe)",
        "image": "bg_astral_sanctum.png",
        "veil": "radial-gradient(ellipse at 50% 22%, rgba(60,42,12,0.14) 0%, "
                "rgba(16,12,6,0.68) 65%, rgba(6,8,8,0.88) 100%)",
    },
    "glacier": {
        "label": "Glacier",
        "full_label": "Glacier (Arctic Cryo-Ring)",
        "image": "bg_lumencore_glacier.png",
        "veil": "radial-gradient(ellipse at 50% 22%, rgba(14,48,78,0.12) 0%, "
                "rgba(6,16,32,0.66) 65%, rgba(3,9,18,0.86) 100%)",
    },
    "orchid": {
        "label": "Orchid",
        "full_label": "Orchid (Velvet Nebula)",
        "image": "",
        "veil": "radial-gradient(ellipse at 50% 22%, rgba(88,28,135,0.14) 0%, "
                "rgba(24,10,38,0.68) 65%, rgba(10,4,18,0.88) 100%)",
    },
    "citadel": {
        "label": "Citadel",
        "full_label": "Citadel (Cyber Core)",
        "image": "bg_tokyo_citadel.png",
        "veil": "radial-gradient(ellipse at 50% 24%, rgba(30,27,75,0.16) 0%, "
                "rgba(9,11,22,0.72) 65%, rgba(5,6,14,0.90) 100%)",
    },
    "custom": {
        "label": "Custom",
        "full_label": "Custom (Uploaded Image)",
        "image": CUSTOM_IMAGE,
        "veil": "radial-gradient(ellipse at 50% 24%, rgba(10,16,28,0.18) 0%, "
                "rgba(6,10,18,0.76) 100%)",
    },
}

# keys stored by the first three-theme release; an old config.json keeps a
# close look instead of snapping to the default
LEGACY_THEMES = {"quantum": "bridge", "console": "citadel", "aether": "glacier"}
LEGACY_BACKGROUNDS = {"command_center": "bridge", "deep_space": "glacier",
                      "plain": "citadel"}


def _pick(value, table, default, aliases=None):
    value = (aliases or {}).get(value, value)
    return value if value in table else default


def resolve_theme(value) -> str:
    return _pick(value, THEMES, DEFAULT_THEME, LEGACY_THEMES)


def resolve_background(value) -> str:
    return _pick(value, BACKGROUNDS, DEFAULT_BACKGROUND, LEGACY_BACKGROUNDS)


def theme_key(cfg) -> str:
    try:
        return resolve_theme((cfg["ui"] or {}).get("theme"))
    except Exception:
        return DEFAULT_THEME


def background_key(cfg) -> str:
    try:
        return resolve_background((cfg["ui"] or {}).get("background"))
    except Exception:
        return DEFAULT_BACKGROUND


def background_path(background: str, asset_dir: str, custom_path: str = "") -> str:
    """The image file a background shows, or "" when it has none on disk."""
    image = BACKGROUNDS[resolve_background(background)]["image"]
    if image == CUSTOM_IMAGE:
        path = custom_path or ""
    else:
        path = os.path.join(asset_dir, image) if image else ""
    return path if path and os.path.isfile(path) else ""


def scene_css(background: str, asset_dir: str, custom_path: str = "") -> str:
    """The `.hc-scene` background for one BACKGROUNDS entry. A missing file
    (built-in or uploaded) leaves the veil alone over the base colour."""
    bg = BACKGROUNDS[resolve_background(background)]
    layers = bg["veil"]
    path = background_path(background, asset_dir, custom_path)
    if path:
        layers += ', url("file://%s")' % path.replace('"', "%22")
    return (".hc-scene {\n  background-color: #0c0f14;\n  background-image: %s;\n"
            "  background-size: cover; background-position: center;\n"
            "  background-repeat: no-repeat;\n}\n" % layers)


# One palette per template (css/chat_templates.css in the mockup). acc/acc2:
# accent + bright accent; card/line: chat card; bar/bar_line: pick bar + state
# chip; dock: composer strip; header/header_line: the top bar.
_PALETTES = {
    "bridge": {"acc": "#38bdf8", "acc2": "#7dd3fc", "rgb": "56,189,248",
               "card": "rgba(11,16,26,0.80)", "line": "rgba(56,189,248,0.36)",
               "bar": "rgba(11,16,26,0.84)", "bar_line": "rgba(56,189,248,0.34)",
               "dock": "rgba(8,12,19,0.86)", "radius": 14,
               "header": "rgba(10,14,22,0.90)", "header_line": "rgba(56,189,248,0.26)"},
    "solar": {"acc": "#fbbf24", "acc2": "#fde68a", "rgb": "251,191,36",
              "card": "rgba(21,15,8,0.80)", "line": "rgba(251,191,36,0.42)",
              "bar": "rgba(24,17,9,0.84)", "bar_line": "rgba(251,191,36,0.38)",
              "dock": "rgba(16,11,6,0.88)", "radius": 14,
              "header": "rgba(20,14,7,0.88)", "header_line": "rgba(245,158,11,0.42)"},
    "glacier": {"acc": "#7dd3fc", "acc2": "#e0f2fe", "rgb": "125,211,252",
                "card": "rgba(8,20,36,0.74)", "line": "rgba(125,211,252,0.44)",
                "bar": "rgba(10,25,44,0.80)", "bar_line": "rgba(125,211,252,0.40)",
                "dock": "rgba(6,15,28,0.84)", "radius": 16,
                "header": "rgba(6,17,31,0.86)", "header_line": "rgba(125,211,252,0.40)"},
    "orchid": {"acc": "#d8b4fe", "acc2": "#f5d0fe", "rgb": "216,180,254",
               "card": "rgba(21,10,32,0.78)", "line": "rgba(216,180,254,0.42)",
               "bar": "rgba(26,12,40,0.82)", "bar_line": "rgba(232,159,125,0.38)",
               "dock": "rgba(15,7,24,0.86)", "radius": 16,
               "header": "rgba(17,9,29,0.88)", "header_line": "rgba(192,132,252,0.40)"},
    "citadel": {"acc": "#7aa2f7", "acc2": "#bb9af7", "rgb": "122,162,247",
                "card": "rgba(9,11,19,0.90)", "line": "rgba(122,162,247,0.44)",
                "bar": "rgba(11,13,23,0.92)", "bar_line": "rgba(122,162,247,0.38)",
                "dock": "rgba(7,8,18,0.94)", "radius": 6,
                "header": "rgba(9,10,22,0.92)", "header_line": "rgba(122,162,247,0.40)"},
    "sanctum": {"acc": "#34d399", "acc2": "#a7f3d0", "rgb": "52,211,153",
                "card": "rgba(8,19,16,0.78)", "line": "rgba(52,211,153,0.40)",
                "bar": "rgba(10,23,19,0.82)", "bar_line": "rgba(52,211,153,0.36)",
                "dock": "rgba(6,14,12,0.86)", "radius": 18,
                "header": "rgba(6,18,17,0.88)", "header_line": "rgba(52,211,153,0.38)"},
}

# every lane-scoped selector is written for both lanes: the base Station CSS
# paints .hc-lane-local amber, and a template must win over it
_TEMPLATE_GTK = """
.hc-header { background-color: %(header)s; border-bottom: 1px solid %(header_line)s; }
.hc-scene .hc-chat-card, .hc-scene .hc-lane-local .hc-chat-card {
  background-color: %(card)s; border: 1px solid %(line)s; border-radius: %(radius)dpx; }
.hc-scene .hc-pick-bar, .hc-scene .hc-lane-local .hc-pick-bar,
.hc-scene .hc-state, .hc-scene .hc-lane-local .hc-state {
  background-color: %(bar)s; border: 1px solid %(bar_line)s; }
.hc-scene .hc-pick-bar, .hc-scene .hc-lane-local .hc-pick-bar {
  border-radius: %(bar_radius)dpx; }
.hc-scene .hc-dock, .hc-scene .hc-lane-local .hc-dock {
  background-color: %(dock)s; border-radius: 0 0 %(radius)dpx %(radius)dpx; }
.hc-scene .hc-lane-label, .hc-scene .hc-lane-local .hc-lane-label {
  color: %(acc)s; border-color: rgba(%(rgb)s,0.34); }
.hc-scene .hc-state-title, .hc-scene .hc-lane-local .hc-state-title { color: %(acc)s; }
.hc-scene .hc-head-chip .hc-head-name,
.hc-scene .hc-lane-local .hc-head-chip .hc-head-name { color: %(acc2)s; }
.hc-scene entry.hc-dock-input, .hc-scene .hc-lane-local entry.hc-dock-input {
  border-color: rgba(%(rgb)s,0.34); }
.hc-scene entry.hc-dock-input:focus, .hc-scene .hc-lane-local entry.hc-dock-input:focus {
  border-color: %(acc)s; }
.hc-scene button.hc-send, .hc-scene .hc-lane-local button.hc-send {
  color: %(acc2)s; border-color: %(acc)s;
  background-image: linear-gradient(135deg, rgba(%(rgb)s,0.24), rgba(%(rgb)s,0.12)); }
.hc-scene .hc-tabs button:checked { color: %(acc2)s; }
"""

# template-specific extras beyond the palette
_EXTRA_GTK = {
    "citadel": """
.hc-scene .hc-state, .hc-scene .hc-card, .hc-spawn-pop { border-radius: 6px; }
.hc-scene .hc-pick-bar label, .hc-scene .hc-dock entry, .hc-scene .hc-state label,
.hc-scene .hc-head-chip label { font-family: monospace; }
.hc-scene entry.hc-dock-input, .hc-scene button.hc-send, .hc-scene button.hc-dock-btn {
  border-radius: 5px; }
""",
}


def theme_css(theme: str) -> str:
    """GTK overrides for one chat template, appended AFTER the base Station
    CSS (same or higher specificity, so later wins)."""
    key = resolve_theme(theme)
    p = dict(_PALETTES[key])
    p["bar_radius"] = min(p["radius"], 10)
    return _TEMPLATE_GTK % p + _EXTRA_GTK.get(key, "")


def chat_body_class(theme: str) -> str:
    return "theme-" + resolve_theme(theme)

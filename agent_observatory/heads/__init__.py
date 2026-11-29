"""heads — the Observatory's floating heads: desktop HologramChat with native voice.

A native GTK3/WebKitGTK application that replaces the browser-tab HologramChat:
floating transparent 3D talking heads on the desktop (reusing the Observatory
HGC Gallery head assets via the shell_lab v2 avatar), native audio capture and
playback (no browser-owned microphone), configurable global hotkeys, and a
full Station window.

Run (system python has gi/WebKit2):  agent_observatory/bin/heads
The Observatory API it talks to: agent_observatory/docs/heads_api.md.
See heads/README.md for the full contract.

Native overlay mechanics (transparency, dodge, bounds) are adapted with
attribution from the existing desktop pet at /home/user/prototype_a
(window.py, motion.py), 2026 — see motion.py/overlay.py headers.
"""
__version__ = "0.1.0"

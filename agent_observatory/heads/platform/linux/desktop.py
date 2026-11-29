"""GLib is the UI scheduler for the Linux GTK client (unchanged behaviour).

Moved behind heads/platform on 2026-11-11 so macOS never imports PyGObject.
"""
from __future__ import annotations


def ui_dispatcher():
    from gi.repository import GLib
    return GLib

"""Screenshot paste / drop for a Station agent lane: the image chip rail over the composer.

Ctrl+V (or Shift+Insert, or the entry's context-menu Paste — all of them are the entry's
``paste-clipboard`` signal) or a drop onto the composer dock stages an image as a chip. The chip
uploads to the Observatory's attachment store through the SAME API the Live composer uses
(``TalkClient.upload_attachment`` → ``POST /api/heads/sessions/<id>/attachments``); Send then carries the
chip ids and the server types the stored path(s) with the caption.

Rules this module keeps (train run 2026-10-25_0002, Phase 3):
  * the clipboard is read ASYNCHRONOUSLY (``request_targets`` → ``request_image`` /
    ``request_uris`` / ``request_text``) — never ``wait_for_*`` on the UI thread. A clipboard
    with no image pastes its text exactly once (the default handler is stopped, so this module
    is the one place that inserts it);
  * drops accept local ``file://`` images and raw image data only — never a network URL or a
    directory;
  * encoding, file reads and uploads run on a worker thread and report back with
    ``GLib.idle_add``. Every async step snapshots (lane, pane, generation) first and a callback
    whose pane changed — or whose chip was removed — is dropped (a late upload is discarded on
    the server, never attached to another session);
  * chips belong to the PANE they were staged for: the rail shows the selected pane's chips;
  * an upload never sends and never arms speech — only Send does.
"""
from __future__ import annotations

import itertools
import logging
import os
import threading
from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

from .station_widgets import _hc

log = logging.getLogger("heads.station")

MAX_BYTES = 5 * 1024 * 1024
IMAGE_EXTS = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}
THUMB_W, THUMB_H = 72, 54
#: LanePanel's transcript minimum (station_lane) and the rail's height when it shows
TRANSCRIPT_MIN_H, RAIL_H = 300, 74
_keys = itertools.count(1)


@dataclass
class Chip:
    pane: str
    name: str
    state: str = "uploading"          # uploading | ready | error
    error: str = ""
    id: str = ""
    width: int = 0
    height: int = 0
    nbytes: int = 0
    thumb: object = None              # GdkPixbuf
    key: int = field(default_factory=lambda: next(_keys))


def image_cap(sup: dict) -> int | None:
    """Images per message for this session, from what the SERVER reported (``/image_support``):
    its one ceiling (``limits.max_per_turn``, the same for every agent) and, only for a CLI with a
    recorded failing test, its own smaller ``max_images``. ``None`` = unknown (the server still
    enforces its ceiling). The Station keeps no count of its own."""
    nums = [n for n in ((sup.get("limits") or {}).get("max_per_turn"), sup.get("max_images"))
            if isinstance(n, int) and n > 0]
    return min(nums) if nums else None


def over_cap_reason(sup: dict, position: int) -> str:
    """Why the chip at ``position`` (0-based among the chips that count) is refused, or ``""``."""
    cap = image_cap(sup)
    if cap is None or position < cap:
        return ""
    own = sup.get("max_images")
    if isinstance(own, int) and 0 < own == cap:
        return (f"{sup.get('cli') or 'this agent'} reads at most {cap} image"
                f"{'s' if cap != 1 else ''} per message — remove this one and send it separately")
    return (f"at most {cap} images per message — remove this one (✕) or send the others first")


def _call_ui(fn, *args):
    """Run ``fn`` on the GTK thread once (GLib.idle_add's False return = do not repeat)."""
    def run():
        fn(*args)
        return False
    GLib.idle_add(run)


def local_image_paths(uris) -> tuple[list[str], int]:
    """The local image files among dropped/pasted URIs (or bare absolute paths), and how many
    entries were refused (network URLs, directories, other file types)."""
    paths, refused = [], 0
    for raw in uris or []:
        raw = str(raw or "").strip()
        if not raw or raw.startswith("#"):
            continue
        if raw.startswith("file://"):
            u = urlparse(raw)
            if u.netloc not in ("", "localhost"):
                refused += 1
                continue
            path = unquote(u.path)
        elif raw.startswith("/"):
            path = raw
        else:
            refused += 1              # http(s)://, data:, relative …
            continue
        if os.path.splitext(path)[1].lower() in IMAGE_EXTS and os.path.isfile(path):
            paths.append(path)
        else:
            refused += 1
    return paths, refused


class AttachRail:
    """The chip rail + paste/drop wiring for one agent lane's composer."""

    def __init__(self, panel):
        self.panel = panel
        self.chips: dict[str, list[Chip]] = {}
        self._support: dict[str, dict] = {}
        self._gen = 0
        self.sending = False
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        _hc(box, "hc-attach-rail")
        box.set_no_show_all(True)
        self.widget = box

    # ------------------------------------------------------------ state
    def pane(self) -> str:
        try:
            return self.panel.st.ctrl.lanes[self.panel.lane_id].pane_id or ""
        except Exception:  # noqa: BLE001
            return ""

    def current(self) -> list[Chip]:
        return self.chips.get(self.pane(), [])

    def busy(self) -> bool:
        return any(c.state == "uploading" for c in self.current())

    def follow_pane(self):
        if self.pane() != getattr(self, "_shown_pane", None):
            self.pane_changed()

    def pane_changed(self):
        """The lane now talks to another session: its chips stay with the old pane, the rail
        shows the new pane's, and any clipboard read in flight is dropped."""
        self._gen += 1
        self.render()

    def _status(self, text: str):
        setter = getattr(self.panel, "set_status", None)
        if callable(setter):
            setter(text)

    def _client(self):
        return getattr(self.panel.st, "client", None)

    def _snapshot(self):
        return (self.panel.lane_id, self.pane(), self._gen)

    def _stale(self, snap) -> bool:
        return snap != self._snapshot()

    # ------------------------------------------------------------ paste
    def on_paste_clipboard(self, entry):
        """``Gtk.Entry::paste-clipboard`` (Ctrl+V, Shift+Insert, context menu). The default
        handler is stopped; this decides, asynchronously, between image(s) and text."""
        entry.stop_emission_by_name("paste-clipboard")
        snap = self._snapshot()
        clip = self._clipboard()
        clip.request_targets(lambda c, atoms, *rest: self._got_targets(c, atoms, snap, entry))
        return True

    @staticmethod
    def _clipboard():
        return Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)   # CLIPBOARD, never PRIMARY

    @staticmethod
    def _has_image(atoms) -> bool:
        return Gtk.targets_include_image(atoms, False)

    @staticmethod
    def _has_uri(atoms) -> bool:
        return Gtk.targets_include_uri(atoms)

    def _got_targets(self, clip, atoms, snap, entry):
        atoms = list(atoms or [])
        if self._stale(snap):
            log.info("[%s] paste dropped: the session changed while reading the clipboard",
                     snap[0])
            return
        if atoms and self._has_image(atoms):
            clip.request_image(lambda c, pixbuf, *rest: self._got_image(pixbuf, snap))
        elif atoms and self._has_uri(atoms):
            clip.request_uris(lambda c, uris, *rest: self._got_uris(c, uris, snap, entry))
        else:
            clip.request_text(lambda c, text, *rest: self._paste_text(entry, text, snap))

    def _got_image(self, pixbuf, snap):
        if self._stale(snap):
            return
        if pixbuf is None:
            self._status("the clipboard image could not be read — nothing attached")
            return
        self.add_pixbuf(pixbuf, "paste")

    def _got_uris(self, clip, uris, snap, entry):
        if self._stale(snap):
            return
        paths, refused = local_image_paths(uris)
        if paths:
            self.add_files(paths, "paste")
            if refused:
                self._status(f"{refused} item(s) skipped — only local PNG, JPEG or WebP "
                             "images can be attached")
            return
        # copied files that are not images: paste their text form, exactly once
        clip.request_text(lambda c, text, *rest: self._paste_text(entry, text, snap))

    @staticmethod
    def _insert(entry, text: str):
        bounds = entry.get_selection_bounds()
        if bounds:
            entry.delete_text(bounds[0], bounds[1])
        pos = entry.insert_text(text, entry.get_position())
        entry.set_position(pos)

    def _paste_text(self, entry, text, snap):
        if self._stale(snap) or not text:
            return
        self._insert(entry, text)

    # ------------------------------------------------------------ drop
    def setup_drop(self, dock, entry):
        """The composer dock takes file and image drops; the entry keeps its own text drops
        but hands a dropped image FILE to the rail instead of typing its path."""
        dock.drag_dest_set(Gtk.DestDefaults.ALL, [], Gdk.DragAction.COPY)
        dock.drag_dest_add_uri_targets()
        dock.drag_dest_add_image_targets()
        dock.connect("drag-data-received", self.on_drag_data)
        entry.drag_dest_add_uri_targets()
        entry.connect("drag-data-received", self.on_entry_drag_data)

    def on_drag_data(self, widget, ctx, x, y, data, info, time_):
        uris = data.get_uris() if data is not None else None
        if uris:
            paths, refused = local_image_paths(uris)
            if paths:
                self.add_files(paths, "drop")
            if refused:
                self._status(f"{refused} item(s) not attached — only local PNG, JPEG or WebP "
                             "image files (no web links or folders)")
            return
        pixbuf = data.get_pixbuf() if data is not None else None
        if pixbuf is not None:
            self.add_pixbuf(pixbuf, "drop")

    def on_entry_drag_data(self, entry, ctx, x, y, data, info, time_):
        uris = data.get_uris() if data is not None else None
        if not uris and data is not None:
            text = data.get_text() or ""
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if lines and all(ln.startswith(("file://", "/")) for ln in lines):
                uris = lines
        paths, _refused = local_image_paths(uris or [])
        if not paths:
            return False                       # ordinary text: the entry inserts it
        entry.stop_emission_by_name("drag-data-received")
        self.add_files(paths, "drop")
        Gtk.drag_finish(ctx, True, False, time_)
        return True

    # ------------------------------------------------------------ staging
    def _over_cap(self, chip: Chip, sup: dict | None) -> str:
        """Why ``chip`` is past the server's per-message ceiling (``""`` if it is not, or the
        ceiling is not known yet). Position = the chips ahead of it that are not already red."""
        lst = list(self.chips.get(chip.pane, []))
        if chip not in lst:
            return ""
        ahead = sum(1 for c in lst[:lst.index(chip)] if c.state != "error")
        return over_cap_reason(sup or {}, ahead)

    def _new_chip(self, pane: str, name: str) -> Chip:
        chip = Chip(pane=pane, name=name)
        self.chips.setdefault(pane, []).append(chip)
        return chip

    def add_pixbuf(self, pixbuf, gesture: str):
        pane = self.pane()
        if not self._ready_to_stage(pane):
            return
        chip = self._new_chip(pane, "screenshot.png")
        chip.width, chip.height = pixbuf.get_width(), pixbuf.get_height()
        chip.thumb = _thumb(pixbuf)
        over = self._over_cap(chip, self._support.get(pane))
        if over:
            self._fail(chip, over)
            return
        self.render()
        snap = self._snapshot()

        def encode():
            ok, buf = pixbuf.save_to_bufferv("png", [], [])
            return bytes(buf) if ok else None
        self._spawn_upload(chip, encode, gesture, snap)

    def add_files(self, paths, gesture: str):
        pane = self.pane()
        if not self._ready_to_stage(pane):
            return
        snap = self._snapshot()
        for path in paths:
            chip = self._new_chip(pane, os.path.basename(path))
            over = self._over_cap(chip, self._support.get(pane))
            if over:
                self._fail(chip, over)
                continue

            def read(path=path, chip=chip):
                if os.path.getsize(path) > MAX_BYTES:
                    raise ValueError("larger than 5 MB")
                with open(path, "rb") as fh:
                    data = fh.read(MAX_BYTES + 1)
                try:
                    pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, THUMB_W, THUMB_H, True)
                    chip.thumb = pb
                except GLib.Error:
                    pass
                return data
            self._spawn_upload(chip, read, gesture, snap)
        self.render()

    def _ready_to_stage(self, pane: str) -> bool:
        if self.panel.lane_id != "cli":
            self._status("images can only be sent to a coding-agent session")
            return False
        if not pane:
            self._status("pick a session first — nothing attached")
            return False
        if self.sending:
            self._status("wait for the send to finish before attaching more")
            return False
        return True

    def _fail(self, chip: Chip, why: str):
        chip.state, chip.error = "error", why
        self.render()

    def _spawn_upload(self, chip: Chip, produce, gesture: str, snap):
        client = self._client()

        def work():
            ok, info = False, {"error": "no Observatory connection"}
            try:
                sup = self._support.get(chip.pane)
                if sup is None and client is not None:
                    sup = client.image_support(chip.pane)
                    if "enabled" in sup and not str(sup.get("reason", "")).startswith(
                            "could not check"):
                        self._support[chip.pane] = sup
                if client is None:
                    pass
                elif not (sup or {}).get("enabled"):
                    info = {"error": (sup or {}).get("reason")
                            or "image paste not supported for this session yet"}
                elif self._over_cap(chip, sup):
                    # the ceiling was not known when the chip was staged (first image for this
                    # session): the server's answer decides now, in the chip's own order
                    info = {"error": self._over_cap(chip, sup)}
                else:
                    data = produce()
                    if data is None:
                        info = {"error": "the image could not be encoded"}
                    elif len(data) > MAX_BYTES:
                        info = {"error": "larger than 5 MB"}
                    else:
                        ok, info = client.upload_attachment(chip.pane, data, chip.name, gesture)
            except Exception as exc:  # noqa: BLE001 — a failed upload is a red chip, never a crash
                ok, info = False, {"error": str(exc) or exc.__class__.__name__}
            _call_ui(self._uploaded, chip, ok, info, snap)
        threading.Thread(target=work, daemon=True, name=f"attach-{chip.key}").start()

    def _uploaded(self, chip: Chip, ok: bool, info: dict, snap):
        alive = chip in self.chips.get(chip.pane, [])
        if not alive:
            # removed while it uploaded: the stored copy belongs to no draft any more
            if ok and info.get("id") and self._client() is not None:
                client, pane, att = self._client(), chip.pane, info["id"]
                threading.Thread(target=lambda: client.discard_attachment(pane, att),
                                 daemon=True).start()
            return
        if ok:
            chip.state, chip.id = "ready", str(info.get("id") or "")
            chip.width = int(info.get("width") or chip.width or 0)
            chip.height = int(info.get("height") or chip.height or 0)
            chip.nbytes = int(info.get("bytes") or 0)
        else:
            chip.state, chip.error = "error", str(info.get("error") or "upload failed")
            if chip.pane == self.pane():
                self._status(f"{chip.name}: {chip.error}")
        if chip.pane == self.pane():
            self.render()

    def remove(self, chip: Chip):
        if self.sending:
            return
        lst = self.chips.get(chip.pane, [])
        if chip in lst:
            lst.remove(chip)
        if chip.id and self._client() is not None:
            client, pane, att = self._client(), chip.pane, chip.id
            threading.Thread(target=lambda: client.discard_attachment(pane, att),
                             daemon=True).start()
        self.render()

    # ------------------------------------------------------------ send
    def for_send(self) -> tuple[list[str], str]:
        """``(ids, problem)``: the ready chips' ids in order, or why Send must wait."""
        chips = self.current()
        if any(c.state == "uploading" for c in chips):
            return [], "wait — an image is still uploading"
        if any(c.state == "error" for c in chips):
            return [], "remove the image marked in red first (✕)"
        return [c.id for c in chips], ""

    def begin_send(self, ids):
        self.sending = True
        self._in_flight = (self.pane(), list(ids))
        self.render()

    def end_send(self, sent: bool):
        """Clear exactly the chips that went out — only when the send was accepted."""
        pane, ids = getattr(self, "_in_flight", ("", []))
        self.sending = False
        self._in_flight = ("", [])
        if sent and ids:
            self.chips[pane] = [c for c in self.chips.get(pane, []) if c.id not in ids]
        self.render()

    # ------------------------------------------------------------ view
    def render(self):
        box = self.widget
        self._shown_pane = self.pane()
        for child in box.get_children():
            box.remove(child)
            child.destroy()
        chips = self.current()
        for chip in chips:
            box.pack_start(self._chip_widget(chip), False, False, 0)
        if chips:
            box.set_no_show_all(False)
            box.show_all()
        else:
            box.hide()
            box.set_no_show_all(True)
        # the transcript gives the rail its height, so showing chips never pushes the
        # composer dock below the window's fold (the page scrolls at its natural height)
        transcript = getattr(self.panel, "transcript", None)
        if transcript is not None:
            transcript.set_size_request(-1, TRANSCRIPT_MIN_H - (RAIL_H if chips else 0))
        sync = getattr(self.panel, "sync_send_state", None)
        if callable(sync):
            sync()

    def _chip_widget(self, chip: Chip):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        _hc(row, "hc-attach-chip", f"hc-attach-{chip.state}")
        img = Gtk.Image()
        if chip.thumb is not None:
            img.set_from_pixbuf(chip.thumb)
        else:
            img.set_from_icon_name("image-x-generic", Gtk.IconSize.DIALOG)
        img.set_size_request(THUMB_W, THUMB_H)
        row.pack_start(img, False, False, 0)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        name = Gtk.Label(label=chip.name)
        name.set_xalign(0)
        name.set_max_width_chars(18)
        name.set_ellipsize(3)            # Pango.EllipsizeMode.END
        _hc(name, "hc-attach-name")
        sub = Gtk.Label(label=("uploading…" if chip.state == "uploading" else
                               chip.error if chip.state == "error" else
                               f"{chip.width}×{chip.height}"
                               + (f" · {max(1, chip.nbytes // 1024)} KB" if chip.nbytes else "")))
        sub.set_xalign(0)
        sub.set_line_wrap(True)
        sub.set_max_width_chars(26)
        sub.set_lines(3)
        sub.set_ellipsize(3)
        _hc(sub, "hc-attach-sub")
        col.pack_start(name, False, False, 0)
        col.pack_start(sub, False, False, 0)
        row.pack_start(col, False, False, 0)
        x = Gtk.Button(label="✕")
        _hc(x, "hc-btn", "hc-attach-x")
        x.set_tooltip_text("remove this image from the message")
        x.set_sensitive(not self.sending)
        x.connect("clicked", lambda _b: self.remove(chip))
        row.pack_start(x, False, False, 0)
        row.set_tooltip_text(chip.error or chip.name)
        return row


def _thumb(pixbuf):
    w, h = pixbuf.get_width(), pixbuf.get_height()
    if w <= 0 or h <= 0:
        return None
    scale = min(THUMB_W / w, THUMB_H / h, 1.0)
    return pixbuf.scale_simple(max(1, int(w * scale)), max(1, int(h * scale)),
                               GdkPixbuf.InterpType.BILINEAR)

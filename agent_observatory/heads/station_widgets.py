"""Small GTK building blocks shared by the Station (station.py) and its lane
columns (station_lane.py): style-class helper, change-only label updates,
shrinkable combos, the header wrap box, the lane reflow box, the masonry settings columns and the
settings card / field / button factories."""
from __future__ import annotations

import logging

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk, Pango  # noqa: E402

log = logging.getLogger("heads.station")


def _set_text(label, text: str):
    """set_text only on change: every set_text queues a resize, and the 1.5 s
    refresh would otherwise reflow the Station (and republish its map) forever."""
    if label.get_text() != text:
        label.set_text(text)


def _hc(widget, *classes):
    ctx = widget.get_style_context()
    for c in classes:
        ctx.add_class(c)
    return widget


def _shrink_combo(combo, width_chars: int = 16):
    """Let a ComboBoxText collapse instead of dictating the window's minimum
    width. A fixed pixel request here (it used to be 300/430/330) is what made
    the Station's minimum content width 1385 px - wider than a 1280x800 desktop
    - so the window could never actually fit (supervisor round #5 item 1).
    Ellipsising the internal cell + width_chars keeps it usable at small sizes."""
    try:
        for cell in combo.get_cells():
            cell.set_property("ellipsize", Pango.EllipsizeMode.END)
            cell.set_property("width-chars", 1)
            cell.set_property("max-width-chars", max(6, width_chars))
        # the explicit request is what actually caps the minimum: content can no
        # longer stretch it, and hexpand still lets it use a wide window
        combo.set_size_request(8 * width_chars, -1)
        combo.set_hexpand(True)
        combo.set_tooltip_text("")
    except Exception:
        log.debug("combo shrink setup failed", exc_info=True)


def _no_wheel(combo):
    """GTK3 combos change their selection on the mouse wheel, so scrolling the
    Settings page over one silently re-picked the speaker (2026-10-25: replies
    went to S/PDIF). The combo's own wheel handler is skipped and the event
    goes on to the page's ScrolledWindow, which scrolls as expected."""
    if getattr(combo, "_hc_no_wheel", False):
        return
    combo._hc_no_wheel = True

    def on_scroll(widget, _event):
        widget.stop_emission_by_name("scroll-event")
        return False
    combo.connect("scroll-event", on_scroll)


def _no_wheel_all(root):
    """Apply _no_wheel to every combo under root (all Stack pages included)."""
    if isinstance(root, Gtk.ComboBox):
        _no_wheel(root)
    if isinstance(root, Gtk.Container):
        for child in root.get_children():
            _no_wheel_all(child)


class _ReflowBox(Gtk.Box):
    """Two lane panels side by side when there is room, stacked when there is
    not. Gtk.Box has no automatic wrapping in GTK3, and the alternative (a
    FlowBox of panels) fought the transcript's own expand logic, so the flip is
    driven from the WINDOW width in StationWindow._relayout_for_width()."""

    BREAK_PX = 1000

    def __init__(self, **kw):
        Gtk.Box.__init__(self, orientation=Gtk.Orientation.HORIZONTAL, **kw)
        self._stacked = False

    def set_stacked(self, stacked: bool) -> bool:
        if stacked == self._stacked:
            return False
        self._stacked = stacked
        self.set_orientation(Gtk.Orientation.VERTICAL if stacked
                             else Gtk.Orientation.HORIZONTAL)
        for c in self.get_children():
            # stacked: give each panel the full width; side-by-side: share it
            self.child_set(c, expand=not stacked, fill=True, padding=0)
        self.queue_resize()
        return True


class _WrapBox(Gtk.Fixed):
    """Children left to right, wrapping like words: each child moves to the
    next row on its own when the row is full. The header uses it (card
    2026-10-28 AU rework #1): a FlowBox lines its children up in columns
    across rows, so adding a group either welded it to its neighbour (raising
    the window's minimum width) or wrapped everything a row early. The
    minimum width is the widest single child; one row when all fit."""

    def __init__(self, column_spacing: int = 8, row_spacing: int = 6):
        Gtk.Fixed.__init__(self)
        self._col = column_spacing
        self._row = row_spacing

    def insert(self, child, _position=-1):
        self.put(child, 0, 0)

    def _frame(self):
        """CSS padding + border of the box itself (the .hc-header padding)."""
        ctx = self.get_style_context()
        st = ctx.get_state()
        p, b = ctx.get_padding(st), ctx.get_border(st)
        return (p.left + b.left, p.top + b.top, p.right + b.right, p.bottom + b.bottom)

    def _visible(self):
        return [c for c in self.get_children() if c.get_visible()]

    def _rows(self, width: int):
        """[(row_height, [(child, w, h), …]), …] for an inner width."""
        rows, row, x = [], [], 0
        for c in self._visible():
            cmin, cnat = c.get_preferred_width()
            w = max(cmin, min(cnat, width))
            if row and x + self._col + w > width:
                rows.append(row)
                row, x = [], 0
            x += (self._col if row else 0) + w
            row.append((c, w, c.get_preferred_height_for_width(w)[1]))
        if row:
            rows.append(row)
        return [(max(h for _c, _w, h in r), r) for r in rows]

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_get_preferred_width(self):
        left, _t, right, _b = self._frame()
        kids = [c.get_preferred_width() for c in self._visible()]
        mn = max((m for m, _n in kids), default=0)
        nat = sum(n for _m, n in kids) + self._col * max(0, len(kids) - 1)
        return mn + left + right, nat + left + right

    def do_get_preferred_height_for_width(self, width):
        left, top, right, bottom = self._frame()
        rows = self._rows(max(1, width - left - right))
        h = sum(rh for rh, _r in rows) + self._row * max(0, len(rows) - 1)
        return h + top + bottom, h + top + bottom

    def do_get_preferred_height(self):
        return self.do_get_preferred_height_for_width(self.do_get_preferred_width()[1])

    def do_get_preferred_width_for_height(self, _height):
        return self.do_get_preferred_width()

    def do_draw(self, cr):
        # Gtk.Fixed paints no CSS box of its own: the .hc-header background
        # and bottom border are drawn here, then the children
        ctx = self.get_style_context()
        w, h = self.get_allocated_width(), self.get_allocated_height()
        Gtk.render_background(ctx, cr, 0, 0, w, h)
        Gtk.render_frame(ctx, cr, 0, 0, w, h)
        return Gtk.Fixed.do_draw(self, cr)

    def do_size_allocate(self, alloc):
        self.set_allocation(alloc)
        left, top, right, _b = self._frame()
        y = alloc.y + top
        for rh, row in self._rows(max(1, alloc.width - left - right)):
            x = alloc.x + left
            for c, w, _h in row:
                rect = Gdk.Rectangle()
                rect.x, rect.y, rect.width, rect.height = x, y, w, rh
                c.size_allocate(rect)
                x += w + self._col
            y += rh + self._row


class _CardColumns(Gtk.Box):
    """Settings cards packed into 1-3 independent columns (masonry): a short
    card never leaves a hole beside a tall one, which a homogeneous FlowBox did
    (operator 2026-10-23: "not space efficient"). Cards keep their insertion
    order, each going to the currently shortest column."""

    def __init__(self, spacing: int = 14):
        Gtk.Box.__init__(self, orientation=Gtk.Orientation.HORIZONTAL, spacing=spacing)
        self.set_homogeneous(True)
        self._spacing = spacing
        self._cards = []
        self._n = 0

    def insert(self, card, _position=-1):
        card.set_valign(Gtk.Align.START)
        self._cards.append(card)
        self._n = 0                      # re-pack on the next set_columns()

    def set_columns(self, n: int) -> bool:
        n = max(1, min(3, int(n)))
        if n == self._n:
            return False
        self._n = n
        for col in self.get_children():
            for c in col.get_children():
                col.remove(c)
            self.remove(col)
        cols = [Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=self._spacing)
                for _ in range(n)]
        for col in cols:
            col.set_valign(Gtk.Align.START)
            self.pack_start(col, True, True, 0)
        heights = [0] * n
        for card in self._cards:
            i = heights.index(min(heights))
            cols[i].pack_start(card, False, False, 0)
            _m, nat = card.get_preferred_height()
            heights[i] += max(nat, 1) + self._spacing
        self.show_all()
        return True


def _card(title: str, note: str = ""):
    """An Observatory-style settings card: gold title, optional note, body box."""
    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    _hc(card, "hc-card")
    t = Gtk.Label(label=title.upper(), xalign=0)
    _hc(t, "hc-card-title")
    card.pack_start(t, False, False, 0)
    if note:
        n = Gtk.Label(label=note, xalign=0)
        n.set_line_wrap(True)
        n.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        n.set_max_width_chars(60)
        n.set_width_chars(1)
        _hc(n, "hc-card-note")
        card.pack_start(n, False, False, 0)
    return card


def _field(label: str, widget, hint: str = ""):
    """Label above control (never a long label beside a squeezed field)."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    lab = Gtk.Label(label=label.upper(), xalign=0)
    _hc(lab, "hc-field-label")
    box.pack_start(lab, False, False, 0)
    box.pack_start(widget, False, False, 0)
    if hint:
        h = Gtk.Label(label=hint, xalign=0)
        h.set_line_wrap(True)
        h.set_max_width_chars(56)
        h.set_width_chars(1)
        _hc(h, "hc-card-note")
        box.pack_start(h, False, False, 0)
    return box


def _btn(label: str, *classes, tooltip: str = "", cb=None):
    b = Gtk.Button(label=label)
    _hc(b, "hc-btn", *classes)
    if tooltip:
        b.set_tooltip_text(tooltip)
    if cb is not None:
        b.connect("clicked", lambda *_: cb())
    return b

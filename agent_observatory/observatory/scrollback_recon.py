"""scrollback_recon — reconstruct READABLE scrollback rows from a raw PTY ring.

WHY THIS EXISTS (the defect, measured live 2026-08-01, pane b1521843b7cc and the
card's pane 10a9d9e5d97c): the grok CLI paints its TUI entirely with ABSOLUTE CURSOR
ADDRESSING and never emits a line feed. Its ptyd ring is one continuous multi-MB blob
(2,065,604 bytes / 0 LF / 0 CR on the card's pane; reproduced on ours: 323,070 bytes,
0 LF, 0 CR, CSI histogram = SGR + CUP only, max row addressed == screen rows). Nothing
is discarded by the ring or the capture path — the line structure is never created at
the PTY level at all. Consequences that shaped the design:

  * xterm.js only gains scrollback rows when lines SCROLL OFF the top (LF, or autowrap
    past the bottom-right corner). A zero-LF stream gives it nothing to lay rows out
    from; what lands in the tile's scrollback instead is resize/reflow fragments of
    absolute-addressed repaint frames — the "broken table borders, stray blocks, rows
    sliding out of alignment" the operator sees scrolling up.
  * No emulator can recover rows that were never emitted. BUT grok wraps every repaint
    in SYNCHRONIZED-OUTPUT markers (CSI ? 2026 h / l — measured: 564 pairs in a 323 KB
    ring), so the ring is an exact sequence of viewport FRAMES. Successive frames are
    overlapping windows into grok's own virtual transcript, and stitching them
    reconstructs every row the terminal ever displayed (validated live: both replies
    of a >1-screen session recovered 100% — 150/150 and 400/400 marker rows).

THREE MODES, picked from the ring's own byte signature (no per-CLI special-casing —
"grok today, potentially any TUI tomorrow"):

  * ``frames``  — the ring has (almost) no LF AND no CR, and DOES use ?2026 sync
    markers: feed it through pyte frame-by-frame and stitch the frames into one
    row sequence (below). The CR clause matters: claude's busy-pane tails are
    zero-LF too, but claude drives its TUI with carriage returns and its tile
    scrollback already shows clean recent lines — taking it onto this path
    changed the dominant runtime for the worse (supervisor gate).
  * ``history`` — the ring scrolls conventionally (has LFs): run it through a pyte
    HistoryScreen; the emulator's own scrollback IS the true terminal scrollback (the
    same rows xterm.js shows for these CLIs, so this path cannot disagree with the
    tile). This covers claude/codex/kimi/qwen/hermes/antigravity/wavefront.
  * ``screen``  — neither (no LF, no sync markers, or CR-driven): only the final
    screen is recoverable. Honest fallback, never garbage.

THE STITCH (``frames`` mode) — per consecutive distinct frames A -> B, for each row of
B that is not pinned (changed in place), not volatile (row index changes in >30% of
frame-to-frame transitions — spinner/timer/status rows) and not blank after
normalisation: if the row already exists verbatim in A it merely slid, skip it; if it
is an extension of a recently appended history row (a line still growing as it
streams), replace that row; otherwise append it. Normalisation maps U+2800 braille
blank to space (grok's splash art is braille; U+2800 is not whitespace, so untreated
it forged false row matches) and strips the trailing scrollbar column. The result is
the pane's visual history in display order: every row the terminal ever showed, once
each, plus in-place updates (spinners rewrite their own row, not the history). It is
a BEST-EFFORT reconstruction, not a logical transcript — transient status rows are
dropped by the volatility filter and mid-stream partial lines may survive next to
their completed form. The per-CLI chat stores remain the conversation source of truth.

COST (stated plainly, the card requires it): reconstruction parses the FULL raw ring
through pyte — measured ≈0.4 s for a 0.4 MB grok ring and ≈5 s for a near-cap
1.9 MB / 2500-frame ring on this machine (pyte's byte parse dominates; the
screen is snapshot per frame by DIRTY-ROW diff, never a full-grid display —
that naive path took >60 s on the same input) — one-off per ring state. The
work is capped at ``_MAX_FRAMES`` frames (deepest scrollback wins) and cached
keyed by a ring fingerprint, so the xterm grid's attach/detach churn reuses one
render per ring state (a re-attach on an unchanged ring is a dict lookup); the
cache holds at most ``_CACHE_MAX`` entries. Nothing is added to ptyd, to the
ring, or to any per-pane steady-state memory — this module runs on demand,
observatory-side only, and the raw ring stays the byte stream every per-CLI
parser already consumes (house precedent: colour_transcript.py renders raw-ring
bytes observatory-side for exactly the same reason). The ws relay never blocks
first paint on it: the replay goes out first, reconstruction lands after.
"""
from __future__ import annotations

import hashlib
import logging
from collections import OrderedDict
from dataclasses import dataclass, field

log = logging.getLogger("agent_observatory")

_SYNC_END = b"\x1b[?2026l"
#: a ring with fewer LFs than this is an absolute-positioned feed, not a scrolling one
_LF_THRESHOLD = 2
#: don't spend CPU reconstructing panes that have barely said anything
_MIN_RING_BYTES = 512
_CACHE_MAX = 8
#: bounds for what we offer to inject into an xterm attach (xterm scrollback is 3000)
INJECT_MAX_ROWS = 2500
INJECT_MAX_BYTES = 600 * 1024
#: pyte HistoryScreen depth for the ``history`` mode
_HISTORY_LINES = 5000
#: growth updates only scan this many rows back from the history tail
_GROWTH_LOOKBACK = 16
#: minimum normalised length for prefix relations (guards short-row false positives)
_PREFIX_MIN = 20


@dataclass
class ReconResult:
    mode: str                 # "frames" | "history" | "screen" | "empty"
    rows: list[str] = field(default_factory=list)
    ring_bytes: int = 0
    ring_newlines: int = 0
    frames: int = 0

    @property
    def text(self) -> str:
        return "\n".join(self.rows)


# ---------------------------------------------------------------------------
# pyte plumbing (tolerant display — mirrors ptyd's daemon._display_lines, kept
# local because the observatory must not import the ptyd package)
# ---------------------------------------------------------------------------

def _new_screen(cols: int, rows: int):
    import pyte
    return pyte.Screen(max(1, min(int(cols or 80), 1000)), max(1, min(int(rows or 24), 400)))


def _display_lines(screen) -> list[str]:
    try:
        return list(screen.display)
    except IndexError:
        # orphaned wide-char stub (see ptyd daemon.py for the full incident note)
        out = []
        for y in range(screen.lines):
            line = screen.buffer[y]
            row = []
            for x in range(screen.columns):
                try:
                    ch = line[x].data
                except Exception:
                    ch = " "
                row.append(ch if ch else " ")
            out.append("".join(row))
        return out


def _norm(row: str) -> str:
    # U+2800 braille blank is not str-whitespace; map it to a real space so splash
    # art rows don't forge false anchor matches. Strip the trailing scrollbar cell.
    return row.replace("⠀", " ").rstrip().rstrip("█").rstrip()


def _prefix_related(a: str, b: str) -> bool:
    return (len(a) >= _PREFIX_MIN and len(b) >= _PREFIX_MIN
            and (a.startswith(b) or b.startswith(a)))


# ---------------------------------------------------------------------------
# frames mode — stitch the ?2026-delimited viewport frames
#
# GEOMETRY ERAS (auditor finding 1, 2026-08-01_0004): a production grok ring spans
# the spawn-geometry era (300x300) AND one or more tile eras (a viewer's FitAddon
# resizes the PTY, e.g. 122x42; ws.py restores spawn geometry on detach, so the
# ring can flip back). Emulating the whole ring at ONE geometry garbles the other
# era's absolute cursor moves and the stitch collapsed to a handful of chrome
# rows (0 of 87 live markers recovered). Resizes are out-of-band (SIGWINCH), so
# the era boundaries are derived from the stream itself: grok full-repaints every
# frame, so a frame's max CUP row/col IS its geometry. Chunks are grouped into
# eras (a geometry change must persist for two frames to count), each era is
# emulated with its own pyte Screen, and the frame sequence is stitched across
# era boundaries (an era transition reads as a full repaint — the stitch's
# append rule absorbs it).
# ---------------------------------------------------------------------------

_CUP_RE = None
#: bound the reconstruction work: with far more sync frames than this, only the
#: most recent ones are stitched (the deep scrollback the operator actually
#: scrolls through). 2500 frames ≈ a 400KB grok ring ≈ a long session.
_MAX_FRAMES = 4000
#: a geometry change must hold for this many consecutive frames to start an era
_ERA_PERSIST = 2


def _cup_re():
    global _CUP_RE
    import re
    if _CUP_RE is None:
        _CUP_RE = re.compile(rb"\x1b\[(\d+);(\d+)H")
    return _CUP_RE


def _frame_chunks(raw: bytes) -> list[bytes]:
    parts = raw.split(_SYNC_END)
    chunks = [p + _SYNC_END for p in parts[:-1]]
    if parts[-1]:
        chunks.append(parts[-1])
    return chunks


def _chunk_rows(chunk: bytes, prev: int) -> int:
    """Max CUP row this chunk paints to. (Era HEIGHT is what matters: absolute
    row addressing changes across a fit-down. Width is NOT measured per chunk —
    painted width varies with content and fragments eras; reconstruction uses
    one generous width for the whole ring, which can never wrap-garble.)"""
    cups = _cup_re().findall(chunk)
    if not cups:
        return prev
    return max(int(r) for r, _ in cups)


def _same_height(a: int, b: int) -> bool:
    return abs(a - b) <= max(4, int(0.10 * max(a, b)))


def _eras(chunks: list[bytes], default_rows: int) -> list[tuple[int, list[bytes]]]:
    """Group chunks into geometry eras by painted HEIGHT (see section comment).
    The initial height comes from the first CUP-bearing chunk, not the caller
    default, so an early splash doesn't pin a whole era to the wrong size."""
    cur_rows = default_rows
    for ch in chunks[:8]:
        if _cup_re().search(ch):
            cur_rows = _chunk_rows(ch, default_rows)
            break
    eras: list[tuple[int, list[bytes]]] = []
    cur: list[bytes] = []
    pend: list[bytes] = []
    pend_rows = None
    for ch in chunks:
        r = _chunk_rows(ch, cur_rows)
        if _same_height(r, cur_rows):
            if pend:
                cur.extend(pend)
                pend, pend_rows = [], None
            cur_rows = max(cur_rows, r)
            cur.append(ch)
        elif pend_rows is not None and _same_height(r, pend_rows):
            pend_rows = max(pend_rows, r)
            pend.append(ch)
            if len(pend) >= _ERA_PERSIST:
                eras.append((cur_rows, cur))
                cur, cur_rows = pend, pend_rows
                pend, pend_rows = [], None
        else:
            # a different height not yet confirmed: the previous pending batch
            # was a straggler repaint — absorb it into the current era.
            if pend:
                cur.extend(pend)
            pend, pend_rows = [ch], r
    if pend:
        if len(pend) >= _ERA_PERSIST:
            eras.append((cur_rows, cur))
            eras.append((pend_rows, pend))
            return eras
        cur.extend(pend)
    eras.append((cur_rows, cur))
    return eras


def _snapshot(screen, prev_rows: list[str], prev_bufs: list) -> None:
    """Update prev_rows in place, re-rendering ONLY rows whose cells changed.

    This is the whole performance story at 300x300 (auditor finding 2): a naive
    ``screen.display`` per sync frame renders 300x300 cells ~2500 times (>60s).
    pyte mutates buffer rows in place, so we copy each row's cell dict (empty
    dicts for blank rows — grok paints content on a small minority of rows) and
    stringify only the changed ones.
    """
    for y in range(screen.lines):
        d = dict(screen.buffer[y])
        if d != prev_bufs[y]:
            prev_bufs[y] = d
            prev_rows[y] = "".join(
                (d[x].data or " ") if x in d else " "
                for x in range(screen.columns)).rstrip()


def _frames_of(raw: bytes, cols: int, rows: int) -> list[list[str]]:
    """Emulate the ring era-by-era, snapshotting the screen at every sync-output
    frame end. Cost is proportional to painted content, not to frames x cells."""
    import pyte
    chunks = _frame_chunks(raw)
    if len(chunks) > _MAX_FRAMES:
        chunks = chunks[-_MAX_FRAMES:]
    frames: list[list[str]] = []
    # one generous width for the whole ring: emulation wider than the real
    # geometry can never wrap content into garbage, only leave trailing space.
    width = min(1000, max(int(cols or 80), 300))
    for er, echunks in _eras(chunks, rows):
        screen = _new_screen(width, er)
        stream = pyte.ByteStream(screen)
        prev_rows = [""] * screen.lines
        prev_bufs = [None] * screen.lines
        for ch in echunks:
            stream.feed(ch)
            _snapshot(screen, prev_rows, prev_bufs)
            frames.append(list(prev_rows))
    # collapse exact repeats (grok repaints identical frames when nothing changed)
    uniq: list[list[str]] = []
    for f in frames:
        if not uniq or f != uniq[-1]:
            uniq.append(f)
    return uniq


_norm_cache: dict = {}


def _cnorm(row: str) -> str:
    """_norm memoised — the stitch asks after the same chrome rows thousands of
    times (frames x rows at 300x300 is ~750k lookups)."""
    n = _norm_cache.get(row)
    if n is None:
        n = _norm(row)
        if len(_norm_cache) > 20000:
            _norm_cache.clear()
        _norm_cache[row] = n
    return n


_VOLATILE_FREQ = 0.6   # row index changing in place in >= this share of transitions
                       # is status chrome (spinner/timer), never transcript content


def _volatile_rows(frames: list[list[str]]) -> set[int]:
    """Status/spinner detection by SLIDE-AWARE in-place edit frequency.

    An index counts as edited in place only when its new text is not explained
    by the viewport sliding: text that exists anywhere in the other frame (at
    whatever index) is content that moved, not an edit. A status row (spinner,
    timer) mutates to text that exists NOWHERE else, on essentially every
    transition; a content row's text always turns up at a neighbouring index
    when the window slides through it. This is what fixed the opencode case:
    there, re-rendered marker lines cycled through a handful of indices so
    often that plain frequency (>= 0.6) marked those indices volatile and the
    stitch silently dropped every tenth marker (auditor rework #2 follow-up).
    """
    if len(frames) < 4:
        return set()
    n_rows = max(len(f) for f in frames)
    changes = [0] * n_rows
    norms = [[_cnorm(r) for r in f] for f in frames]
    sets = [{n for n in f if n} for f in norms]
    for fi in range(len(frames) - 1):
        a, b = norms[fi], norms[fi + 1]
        aset, bset = sets[fi], sets[fi + 1]
        for i in range(min(len(a), len(b))):
            ai, bi = a[i], b[i]
            if not ai or not bi or ai == bi:
                continue
            if bi in aset or ai in bset:
                continue                      # slid, not edited in place
            changes[i] += 1
    limit = _VOLATILE_FREQ * (len(frames) - 1)
    return {i for i, c in enumerate(changes) if c >= limit}


_SPINNER_CHARS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _skeleton(s: str) -> str:
    return "".join(ch for ch in s if not ch.isdigit() and ch not in _SPINNER_CHARS)


def _in_place_status(a: str, b: str) -> bool:
    """True when b is the SAME status row as a with only its volatile fields
    (digits / spinner glyphs) changed — a timer or spinner edited in place.
    Requires a letter in the shared skeleton so a streaming data row (digits
    and punctuation only) is never mistaken for a status line.
    """
    if not a or not b:
        return False
    sa, sb = _skeleton(a), _skeleton(b)
    return sa == sb and any(ch.isalpha() for ch in sa)


def _stitch(frames: list[list[str]]) -> tuple[list[str], list[int]]:
    """Merge the frame sequence into one visual-history row list (see docstring).

    Returns (rows, frame_index_per_row): the frame each row was born in lets
    _compact tell a re-rendered copy (different frame) apart from deliberate
    structure repeated within one frame (a table's identical separators)."""
    if not frames:
        return [], []
    _norm_cache.clear()
    volatile = _volatile_rows(frames)
    hist: list[str] = []
    hist_norms: list[str] = []            # parallel to hist; growth lookback reads it
    hist_frames: list[int] = []           # parallel to hist; _compact reads it
    prev: list[str] | None = None
    prev_norms: list[str] | None = None
    for fidx, cur in enumerate(frames):
        if prev is None:
            for i, r in enumerate(cur):
                n = _cnorm(r)
                if i not in volatile and n:
                    hist.append(r)
                    hist_norms.append(n)
                    hist_frames.append(fidx)
            prev = cur
            prev_norms = [_cnorm(r) for r in cur]
            continue
        cur_norms = [_cnorm(r) for r in cur]
        prev_set = {n for n in prev_norms if n}
        shared = min(len(prev_norms), len(cur_norms))
        pinned = {i for i in range(shared) if prev_norms[i] == cur_norms[i]}
        # a "tick" transition: only a couple of rows changed — those are status
        # chrome (spinner/timer). In a SLIDE many rows change at once, and a
        # digit-only difference then means content, not a timer.
        n_changed = sum(1 for i in range(len(cur_norms))
                        if i not in pinned and cur_norms[i])
        is_tick = n_changed <= 3
        for i, row in enumerate(cur):
            if i in volatile or i in pinned:
                continue
            n = cur_norms[i]
            if not n or n in prev_set:
                continue                       # slid within the viewport, or blank
            if is_tick and i < len(prev_norms) and _in_place_status(prev_norms[i], n):
                continue                       # status row edited in place (transient)
            merged = False
            for h in range(len(hist) - 1, max(-1, len(hist) - 1 - _GROWTH_LOOKBACK), -1):
                nh = hist_norms[h]
                if not nh:
                    continue
                if len(n) > len(nh) and n.startswith(nh):
                    hist[h] = row              # the line is still streaming: grow it
                    hist_norms[h] = n
                    merged = True
                    break
                if _prefix_related(nh, n):
                    merged = True              # recent partial already recorded
                    break
            if not merged:
                hist.append(row)
                hist_norms.append(n)
                hist_frames.append(fidx)
        prev = cur
        prev_norms = cur_norms
    # trim leading blank rows (pre-splash empties)
    while hist and not hist_norms[0]:
        hist.pop(0)
        hist_norms.pop(0)
        hist_frames.pop(0)
    return hist, hist_frames


def _compact(hist: list[str], hist_frames: list[int]) -> list[str]:
    """Drop later RE-RENDER duplicates of a long row, keeping the first
    occurrence — but never collapse rows born in the SAME frame.

    opencode does not slide a viewport the way grok does — it re-renders the
    whole reply block on many frames, and the stitch (append-only, growth
    lookback 16) then records the block ~10x: a 120-line reply inflated to
    5,411 rows on the live audit ring, and the 2500-row injection bound cut the
    reply's beginning (auditor rework #1 finding). Every re-rendered copy is
    byte-identical to the first, so cross-frame first-occurrence dedupe is
    exact for that pattern. The frame index is what keeps this honest: two
    identical rows inside ONE logical frame — the separators of a table, a
    repeated border — are structure, not re-renders, and collapsing them broke
    table borders, the card's explicit defect (auditor rework #2 finding).
    Blank/short rows (< 8 normalised chars) are never deduped: they carry
    layout and may repeat freely. Honestly noted limitation: verbatim content
    repeated across DIFFERENT frames (the same command run twice) still
    collapses to its first occurrence — the right trade for a best-effort
    visual scrollback; the per-CLI stores remain the exact transcript source.
    """
    seen: dict[str, set[int]] = {}
    out: list[str] = []
    for row, fidx in zip(hist, hist_frames):
        n = _cnorm(row)
        if len(n) >= 8:
            frames_seen = seen.get(n)
            if frames_seen and fidx not in frames_seen:
                continue                  # re-render of a row born in an earlier frame
            seen.setdefault(n, set()).add(fidx)
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# history mode — the ring scrolls conventionally: emulate and read the emulator's
# own scrollback (identical semantics to what xterm.js shows these panes live)
# ---------------------------------------------------------------------------

def _history_rows(raw: bytes, cols: int, rows: int) -> list[str]:
    import pyte
    cols = max(1, min(int(cols or 80), 1000))
    rows = max(1, min(int(rows or 24), 400))
    screen = pyte.HistoryScreen(cols, rows, history=_HISTORY_LINES, ratio=0.5)
    stream = pyte.ByteStream(screen)
    stream.feed(raw)
    out: list[str] = []

    def fmt(line) -> str:
        return "".join((line[x].data or " ") for x in sorted(line)).rstrip()

    for line in screen.history.top:
        out.append(fmt(line))
    out.extend(l.rstrip() for l in _display_lines(screen))
    for line in screen.history.bottom:
        out.append(fmt(line))
    while out and not out[0]:
        out.pop(0)
    return out


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def reconstruct(raw: bytes, cols: int, rows: int) -> ReconResult:
    """Reconstruct readable scrollback rows from a raw PTY ring.

    Never raises: any internal failure degrades to the plain current-screen render
    (a scrollback view must not take down the pane it mirrors).
    """
    res = ReconResult(mode="empty", ring_bytes=len(raw), ring_newlines=raw.count(b"\n"))
    if not raw or len(raw) < _MIN_RING_BYTES:
        return res
    try:
        if res.ring_newlines > _LF_THRESHOLD:
            res.mode = "history"
            res.rows = _history_rows(raw, cols, rows)
        elif _SYNC_END in raw and raw.count(b"\r") <= _LF_THRESHOLD:
            res.mode = "frames"
            frames = _frames_of(raw, cols, rows)
            res.frames = len(frames)
            # output rows are normalized (braille blank -> space, trailing scrollbar
            # column stripped): a TUI paints its scrollbar with a wide space-fill in
            # front of it, and emitting that fill would wrap every row in the view.
            stitched, stitched_frames = _stitch(frames)
            res.rows = [_norm(r) for r in _compact(stitched, stitched_frames)]
        else:
            res.mode = "screen"
            screen = _new_screen(cols, rows)
            import pyte
            stream = pyte.ByteStream(screen)
            stream.feed(raw)
            res.rows = [l.rstrip() for l in _display_lines(screen)]
    except Exception as exc:                                  # pragma: no cover
        log.warning("scrollback reconstruction failed (%r); falling back to strip", exc)
        res.mode = "fallback"
        res.rows = _strip_ansi(raw).split("\n")
    return res


# last-resort only, when emulation itself blows up (same regex as ptyd's daemon)
_ANSI_RE = None


def _strip_ansi(raw: bytes) -> str:
    global _ANSI_RE
    import re
    if _ANSI_RE is None:
        _ANSI_RE = re.compile(
            rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
            rb"|\x1b[P^_].*?\x1b\\"
            rb"|\x1b\[[0-9;?]*[ -/]*[@-~]"
            rb"|\x1b[@-Z\\-_]"
            rb"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]",
            re.DOTALL,
        )
    return _ANSI_RE.sub(b"", raw).decode("utf-8", "replace")


def _fingerprint(raw: bytes, cols: int, rows: int) -> str:
    h = hashlib.sha1()
    h.update(raw[:65536])
    h.update(raw[-65536:])
    h.update(str((len(raw), cols, rows)).encode())
    return h.hexdigest()


_cache: "OrderedDict[str, ReconResult]" = OrderedDict()


def reconstruct_cached(raw: bytes, cols: int, rows: int) -> ReconResult:
    """reconstruct() memoised by ring fingerprint — the xterm grid re-attaches panes
    on every page swap; without this each swap re-parses a multi-MB ring."""
    key = _fingerprint(raw, cols, rows)
    hit = _cache.get(key)
    if hit is not None:
        _cache.move_to_end(key)
        return hit
    res = reconstruct(raw, cols, rows)
    _cache[key] = res
    if len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)
    return res


def injectable(raw: bytes, cols: int, rows: int, scroll_rows: int | None = None) -> bytes:
    """The byte block the ws relay writes to a grok-like pane's xterm buffer
    (AFTER the attach replay — first paint never waits on this): the
    reconstructed rows written at the BOTTOM of the buffer with line-feed
    scrolls, so xterm moves them into its scrollback (the only mechanism xterm.js
    turns into scrollback — verified with @xterm/headless: ``CSI n S`` scroll-ups
    are DISCARDED, LF-driven scrolls are kept).

    Shape: ``CUP(scroll_rows;1)`` + the rows (each + LF) + ``scroll_rows+1`` bare
    LFs. The trailing LFs push the whole block into scrollback; the few blank
    rows they drag in land between the reconstruction and the live screen, never
    between its rows. The app's next repaint (the relay nudges a resize after
    sending this) restores the live screen.
    ``scroll_rows`` is the TILE's CURRENT buffer height (tracked from the
    browser's resize messages; the spawn geometry before any fit-down), which is
    what the scroll math must match, not necessarily the session's live rows.

    ``b""`` when the pane's ring is a conventional scroller (its xterm scrollback
    already works — injecting anything there would CHANGE the eight healthy CLIs,
    the card's hard gate) or when there is nothing meaningful to show.

    The full-ring signature check comes FIRST (auditor rework #4 finding): the
    relay's cheap gate inspects only the capped 128KB replay tail, and a
    conventional CLI mid absolute-repaint (codex measured live: 128KB tail LF=0
    CR=0, full 2MB ring LF=4,317) slips past it — the relay then fetched and
    pyte-parsed the whole ring for seconds just to send nothing. Two byte-counts
    on the full ring cost ~2ms and reject that case before any emulation.
    """
    if not looks_absolute_positioned(raw, _MIN_RING_BYTES):
        return b""
    res = reconstruct_cached(raw, cols, rows)
    if res.mode != "frames":
        return b""
    sr = max(1, min(int(scroll_rows or rows or 24), 400))
    lines = res.rows[-INJECT_MAX_ROWS:]
    lines.append("\x1b[2m── reconstructed scrollback above · live screen below ──\x1b[0m")
    out = "\r\n".join(lines) + "\r\n"
    data = out.encode("utf-8", "replace")
    if len(data) > INJECT_MAX_BYTES:
        data = data[-INJECT_MAX_BYTES:]
        data = data[data.index(b"\n") + 1:] if b"\n" in data else data
    return b"\x1b[%d;1H" % sr + data + b"\r\n" * (sr + 1)


def looks_absolute_positioned(replay_frame: bytes, min_bytes: int = 4096) -> bool:
    """Cheap gate for the ws relay: does this replay frame come from a feed with
    NO line-advancing bytes at all (grok/opencode: zero LF AND zero CR)? Decided
    on the frame ptyd already sends, so healthy CLIs never pay for a fetch.

    The CR half is load-bearing (supervisor gate, 2026-08-01_0004): a busy
    production claude pane's 128KB tail is zero-LF too — but claude drives its
    TUI with carriage returns (measured: tail LF=0, CR=10,331), and its tile
    scrollback TODAY already shows a clean contiguous run of recent lines, so
    injecting would CHANGE the dominant runtime for the worse. grok/opencode
    paint with absolute cursor moves only: measured LF=0, CR=0 on every live
    ring this card produced.

    Deliberately a HIGHER floor than ``_MIN_RING_BYTES``: a small ring's content
    fits one screen, so there is nothing to scroll back to and no injection is
    worth a full-ring fetch; the read endpoint reconstructs small rings fine."""
    return (len(replay_frame) >= min_bytes
            and replay_frame.count(b"\n") <= _LF_THRESHOLD
            and replay_frame.count(b"\r") <= _LF_THRESHOLD)

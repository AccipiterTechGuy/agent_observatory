"""Operator-editable role-prompt BOXES for the /crew presets (S1–S7, R8/R9) — the STORAGE layer.

One plain .txt per role SLOT of a preset, under ``crew/prompt_boxes/<preset>/<slot>.txt``.
The crew equivalent of the train's ``train/role_prompts.json`` — and NOT the same thing: the
train boxes stay where they are, these are read by the /crew engines only (see the tree's
README.md).

A briefing = **[editable ROLE-INSTRUCTION body] + [engine-owned PROTOCOL block]**. Only the
BODY lives in a box. The protocol half (join line, verdict grammar, turn rules, log paths) is
appended by the engine and is not editable here — an operator edit can make an agent dumber,
never make the engine blind.

Slot names come from ``presets.py`` (:func:`slots`), never from the filesystem:

* a role that appears once in the preset's order  -> ``CO.txt``
* a role REPEATED in the preset's order           -> ``CO-1.txt`` / ``CO-2.txt`` (dash, never ``#``)
  (no crew preset repeats a role today — S8/S9, the two that did, are retired. R8/R9 repeat the
  researcher, but research presets follow their own rule, below. The numbering stays because the
  slot name is derived from ``presets.py``, so a preset that repeats a role again just works.)
* the researcher, which has two flavours          -> ``RS-repo.txt`` / ``RS-fresh.txt``
  (which of the two the engine serves is a data choice — the crew's ``research_mode`` field)
* a RESEARCH preset WITH a synthesizer (R9)       -> ``RS.txt`` (every researcher) +
  ``SY.txt`` (the synthesis) — :data:`RESEARCH_SLOTS`
* a RESEARCH preset WITHOUT one (R8, the pair)     -> ``RS-1.txt`` / ``RS-2.txt`` — one box per
  agent; the LAST researcher writes the synthesis, so its box carries the synthesis section at
  its end. Both kinds are served by ``roles._render_research_briefing`` via ``roles.research_body``

The consumer is ``roles.operator_body`` — the ONE injection seam — for the presets listed in
``roles.WIRED_BOX_PRESETS`` (S1–S6 of engine A, one preset per wiring card, plus S7 — the
reclaimed code, now engine C's linear pipeline, wired here for the first time; its box dir,
``prompt_boxes/S7/``, survived the old hub's retirement untouched and is what serves it — see
``presets.py``'s module docstring), which picks the slot for a role with ``roles.box_slot``
(that is where the RS flavour is chosen). An absent, empty, oversized
or unreadable box must all read as "no override" (``None``), so that role simply gets its
built-in briefing rather than the crew breaking. Hence :func:`read` never raises; only
:func:`write` (the editor UI on /crew and in Settings) validates and rejects.

TWO TREES, one written::

    crew/prompt_boxes/          LIVE   — read(), write()        — what the crew ENGINES serve
    crew/prompt_boxes_defaults/ SEEDED — read_default() ONLY    — what [Load defaults] fills from

The mirror is an operator-seeded, read-only backup (:func:`defaults_dir`): the editor's "Load
defaults" button fills the textareas from it, and the operator still has to press "Save prompts"
for anything to reach the live tree. Nothing in this module — and nothing in the app — writes it.
"""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from common import atomic

from . import presets as presets_mod

log = logging.getLogger("crew.prompt_boxes")

#: Per-box size cap (characters), same number the train caps a role prompt at. READ clamps an
#: oversized body to this (warn once — a fat box must never stop a crew); WRITE rejects it, so
#: the operator's text is never silently truncated on the way in.
MAX_BOX_CHARS = 8000

#: The researcher's two boxes: one crew, one RS role, two flavours of brief (repo-mapping vs
#: fresh online research). The engine picks by the crew's ``research_mode`` field.
RS_FLAVOURS = ("repo", "fresh")

#: The boxes of a RESEARCH preset that has a dedicated synthesizer (R9, engine R): one per role
#: KIND, not per pane. ``RS`` is served to EVERY researcher (R9's researcher count comes from the
#: assignments, so a per-pane slot could not be named in advance), ``SY`` to the synthesizer.
#: A research preset WITHOUT an ``SY`` role (R8, the pair) has a fixed researcher count, so it
#: gets one box per agent instead — ``RS-1``, ``RS-2`` (see :func:`slots`); its LAST researcher
#: writes the synthesis, and that box carries the synthesis section at its end.
RESEARCH_SLOTS = ("RS", "SY")


class InvalidBox(ValueError):
    """A write the storage layer refuses: unknown preset/slot, non-string, or oversized body."""


def boxes_dir() -> Path:
    """Root of the LIVE box tree — the packaged ``crew/prompt_boxes/``, or an override dir.

    ``OBSERVATORY_CREW_PROMPT_BOXES_DIR`` is read on every call (tests point it at a tmp tree;
    nothing in the repo sets it).
    """
    env = os.environ.get("OBSERVATORY_CREW_PROMPT_BOXES_DIR", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parent / "prompt_boxes"


def defaults_dir() -> Path:
    """Root of the operator-seeded DEFAULTS mirror — ``crew/prompt_boxes_defaults/``.

    The read-only backup the editor's "Load defaults" button fills the textareas from (the
    operator still presses "Save prompts" to apply it — filling persists nothing). The crew
    equivalent of the train's ``train/role_prompts.defaults.json``: hand-maintained, seeded by
    an operator copying the live tree, and NEVER written by this module or by the app — the only
    way to update a seed is to edit the file. Overridable for tests with
    ``OBSERVATORY_CREW_PROMPT_BOXES_DEFAULTS_DIR``; independent of the live tree's override,
    because the two trees are two different things (the live one is what a crew is served).
    """
    env = os.environ.get("OBSERVATORY_CREW_PROMPT_BOXES_DEFAULTS_DIR", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parent / "prompt_boxes_defaults"


def boxed_presets() -> tuple:
    """The preset codes that have boxes: every preset in ``presets.py`` — the crew presets
    (engine A's S1-S6, engine C's S7, the reborn linear pipeline) and the research presets
    (engine R's R8/R9).

    The research crews render a dedicated research brief rather than the crew role briefings;
    their boxes (:data:`RESEARCH_SLOTS`) feed the instruction part of that brief, and the brief's
    engine-owned half (output folders, the independence rule, the STATUS.txt row flips) stays in
    ``roles._render_research_briefing``.
    """
    return tuple(code for code, p in presets_mod.PRESETS.items() if p.engine in ("A", "C", "R"))


def slots(preset: str) -> tuple:
    """The ordered role SLOTS of one preset — i.e. exactly the .txt files its dir must hold.

    Duplicate codes become ``CO-1``/``CO-2``, in the order they appear; ``RS`` becomes its two
    flavours. A RESEARCH preset (engine R) with an ``SY`` role has :data:`RESEARCH_SLOTS` — one
    box per role kind, shared by every researcher; one without (R8) has one box per agent,
    ``RS-1``/``RS-2``. ``()`` for an unknown (or RETIRED — S8/S9) or unboxed preset,
    which is what makes every read/write below refuse such a code instead of raising.
    """
    p = presets_mod.get(preset)
    if p is None or p.code not in boxed_presets():
        return ()
    if p.engine == "R":
        if "SY" in p.order:
            return RESEARCH_SLOTS
        n = sum(1 for c in p.order if c == "RS")
        return tuple(f"RS-{i}" for i in range(1, n + 1))
    counts = {}
    for code in p.order:
        counts[code] = counts.get(code, 0) + 1
    seen = {}
    out = []
    for code in p.order:
        if code == "RS" and counts[code] == 1:
            out.extend(f"RS-{flavour}" for flavour in RS_FLAVOURS)
            continue
        if counts[code] > 1:
            seen[code] = seen.get(code, 0) + 1
            out.append(f"{code}-{seen[code]}")
        else:
            out.append(code)
    return tuple(out)


def _canon(preset: str, role: str):
    """(preset code, slot name) as the tree spells them, or ``None`` when either is unknown.

    Tolerant of what the caller has in hand: case, surrounding space, and the engine's own
    ``CO#1`` duplicate-key form (``models.role_token``) — which the tree spells ``CO-1``.
    """
    p = presets_mod.get(preset)
    if p is None:
        return None
    wanted = (role or "").strip().replace("#", "-").lower()
    for slot in slots(p.code):
        if slot.lower() == wanted:
            return p.code, slot
    return None


def path(preset: str, role: str):
    """Absolute path of one LIVE box, or ``None`` when the preset/role is not in ``presets.py``."""
    canon = _canon(preset, role)
    if canon is None:
        return None
    code, slot = canon
    return boxes_dir() / code / f"{slot}.txt"


def default_path(preset: str, role: str):
    """Absolute path of one SEEDED box in the defaults mirror, or ``None`` (unknown preset/role).

    Same layout as :func:`path`, one tree over — nothing writes here (see :func:`defaults_dir`).
    """
    canon = _canon(preset, role)
    if canon is None:
        return None
    code, slot = canon
    return defaults_dir() / code / f"{slot}.txt"


#: Keys already warned about, so a permanently broken box logs once per process, not per read.
_warned = set()


def _warn_once(key: str, msg: str) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning("%s", msg)


def _read_file(p: Path):
    """One box file's body, or ``None`` for every non-answer. Never raises (see :func:`read`)."""
    try:
        body = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        _warn_once(f"unreadable:{p}", f"prompt box {p} unreadable ({exc}) — using the default")
        return None
    body = body.strip()
    if not body:
        return None
    if len(body) > MAX_BOX_CHARS:
        _warn_once(f"oversize:{p}",
                   f"prompt box {p} is {len(body)} chars — clamped to {MAX_BOX_CHARS}")
        body = body[:MAX_BOX_CHARS]
    return body


def read(preset: str, role: str):
    """The saved body for one role slot, or ``None`` = "no override, use the built-in default".

    ``None`` for every non-answer: unknown preset/role, missing file, blank/whitespace-only
    body, or a file that cannot be read (unreadable, not a file, not UTF-8) — the last one
    also logs one WARNING. NEVER raises: a broken box degrades a briefing to its default, it
    does not break a crew. An oversized body is clamped to :data:`MAX_BOX_CHARS` (one WARNING).
    """
    p = path(preset, role)
    if p is None:
        _warn_once(f"unknown:{preset}/{role}",
                   f"prompt box: no such preset/role {preset!r}/{role!r} in presets.py — ignoring")
        return None
    return _read_file(p)


def read_default(preset: str, role: str):
    """The operator-SEEDED body for one role slot from the defaults mirror, or ``None``.

    The read-only twin of :func:`read`, one tree over (:func:`defaults_dir`) — what the editor's
    "Load defaults" button offers to fill a textarea with. Deliberately the SAME tolerance, from
    the same helper: a missing mirror (the tree is an operator artifact — a fresh checkout has
    none), a missing/blank/corrupt/unreadable file all read as ``None`` = "no seed for this box"
    (the UI then hides the button), and an oversized seed is clamped to :data:`MAX_BOX_CHARS`.
    Never raises, and never a write: no crew and no save path depends on this tree existing.
    """
    p = default_path(preset, role)
    if p is None:
        _warn_once(f"unknown-default:{preset}/{role}",
                   f"prompt box default: no such preset/role {preset!r}/{role!r} — ignoring")
        return None
    return _read_file(p)


def write(preset: str, role: str, body: str) -> str:
    """Save one box (atomically) and return the body as stored.

    The validating half of the pair — this is what the coming editor UI calls, so an unknown
    preset/role, a non-string, or an oversized body is REJECTED (:class:`InvalidBox`), never
    truncated. The body is stripped; saving a blank one clears the box (the file is removed),
    which reads back as ``None`` = the built-in default.
    """
    canon = _canon(preset, role)
    if canon is None:
        raise InvalidBox(f"no such preset/role: {preset!r}/{role!r}")
    if not isinstance(body, str):
        raise InvalidBox(f"prompt box {canon[0]}/{canon[1]} body must be a string")
    text = body.strip()
    if len(text) > MAX_BOX_CHARS:
        raise InvalidBox(f"prompt box {canon[0]}/{canon[1]} too large "
                         f"({len(text)} chars; {MAX_BOX_CHARS} char cap)")
    p = path(preset, role)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not text:
        p.unlink(missing_ok=True)
        return ""
    # A UNIQUE staging file per call, beside the target (same filesystem, so os.replace is
    # atomic). A shared `<box>.tmp` would make two concurrent saves of the SAME box race:
    # the first replace() renames the staging file away and the second call then writes or
    # replaces a path that no longer exists (FileNotFoundError). mkstemp is 0600 by default;
    # a box is world-readable like the seeded ones.
    fd, name = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        os.chmod(tmp, 0o644)
        atomic.replace(tmp, p)   # retried while a reader / another writer holds it (Windows)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return text

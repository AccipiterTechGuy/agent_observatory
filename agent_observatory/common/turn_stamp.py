"""THE SUITE'S TURN STAMP — one rule for every message the suite types into a pane for a turn.

Every message an engine types into an agent's pane to give it a turn starts with::

    Your turn on <system> <id> (<ROLE>).

``<system>`` names the engine that drives the pane:

* ``coding session`` — the Crew Train (``conveyor_engine``), ``<id>`` the run id
  (``Your turn on coding session 2026-11-28_0002 (coder).``);
* ``crew`` — the Crew Deck (``crew``), ``<id>`` the crew id
  (``Your turn on crew crew-2026-07-11_0002 (supervisor).``);
* ``Space Hub run`` — RESERVED for Space Hub, which lives in its own repository and imports nothing
  from the Observatory: it adopts the format by writing the same words, never by importing this.

``<ROLE>`` is the role's log token (``coder``, ``auditor``, ``supervisor``, ``tester`` …). What
follows the stamp is each engine's own wording.

WHY ONE STAMP (owner, 2026-11-27). When the send gate cannot finish the suite's own send — a screen
read timed out, the guard no longer counts the box's text as the machine's — the engine may later
press Enter on that message ITSELF, but only when the box holds the suite's own text and nothing
else (:func:`observatory.actions.finish_own_send`). It remembers what it typed per pane; when that
memory is gone (the Observatory restarted since it typed), the box may instead hold ONE message
with THIS pane's own stamp — its own run or crew id and its own role — and nothing before or after
it (:func:`recognise`). Another run's id, another role, extra text, or a stamp merely quoted in the
pane's output above the box never counts.

Pure: no I/O, no imports from the engines.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

#: The engines that type turns, and the words their stamp uses for themselves.
SYSTEMS = {
    "train": "coding session",
    "crew": "crew",
    "space_hub": "Space Hub run",        # reserved (Space Hub's own repository)
}

_PREFIX = "Your turn on "
#: ``Your turn on <system> <id> (<ROLE>).`` — the system is one of :data:`SYSTEMS`' words, the id
#: and the role carry no spaces or parentheses.
_STAMP_RE = re.compile(
    r"Your turn on (?P<system>" + "|".join(re.escape(w) for w in SYSTEMS.values())
    + r") (?P<id>[^\s()]+) \((?P<role>[^\s()]+)\)\.")


@dataclass(frozen=True)
class Stamp:
    """A parsed stamp: the engine key (``train`` / ``crew`` / ``space_hub``), the id, the role."""
    system: str
    id: str
    role: str

    def text(self) -> str:
        return stamp(self.system, self.id, self.role)


def stamp(system: str, run_id: str, role: str) -> str:
    """``Your turn on <system words> <run_id> (<role>).`` — ``system`` is a key of
    :data:`SYSTEMS` (``train`` / ``crew`` / ``space_hub``)."""
    words = SYSTEMS.get(system)
    if words is None:
        raise ValueError(f"unknown stamp system: {system!r}")
    # built as given — a turn message never fails to build; an id or role with spaces or
    # parentheses simply never parses back (:func:`parse`), so it is never recognised either
    return f"{_PREFIX}{words} {str(run_id).strip()} ({str(role).strip()})."


def stamped(system: str, run_id: str, role: str, rest: str = "") -> str:
    """A turn message: the stamp, then the engine's own wording."""
    rest = str(rest or "").strip()
    return stamp(system, run_id, role) + (f" {rest}" if rest else "")


def parse(text: str) -> Optional[Stamp]:
    """The stamp ``text`` STARTS with (whitespace-flattened), else ``None``."""
    flat = " ".join(str(text or "").split())
    m = _STAMP_RE.match(flat)
    if m is None:
        return None
    system = next(k for k, w in SYSTEMS.items() if w == m.group("system"))
    return Stamp(system=system, id=m.group("id"), role=m.group("role"))


def recognise(box, system: str, run_id: str, role: str, *, bodies: tuple = ()) -> bool:
    """True iff ``box`` — an input box (``common.popups.InputBox``) or its rows as drawn — holds
    ONE stamped message naming THIS pane's own ``system``, ``run_id`` and ``role``, and nothing
    else:

    * it STARTS with exactly that stamp (nothing typed before it; another run's id or another
      role is another stamp);
    * the stamp is there ONCE (two messages, or a second one pasted after it, are not one);
    * the box holds EXACTLY the stamp followed by one of ``bodies`` — the wordings the engine
      itself builds after its stamp for this pane — character for character, its rows broken
      only where the CLI's own wrapping is proven (``common.popups.box_holds_exactly``): an extra
      or a missing space, a deleted word separator, any text before, inside or after it fails.
      With no ``bodies`` given nothing after the stamp can be checked, so nothing is recognised.
    """
    from common import popups                 # lazy: this module stays importable on its own
    if isinstance(box, popups.InputBox):
        flat = " ".join(" ".join(box.text).split())
    else:
        lines = box.splitlines() if isinstance(box, str) else [str(r) for r in box or ()]
        flat = " ".join(" ".join(lines).split())
    own = stamp(system, run_id, role)
    if not flat.startswith(own) or flat.count(_PREFIX) != 1:
        return False
    return any(popups.box_holds_exactly(box, stamped(system, run_id, role, b))
               for b in bodies if b)

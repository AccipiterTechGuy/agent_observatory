"""The shape every vendor parser produces — deliberately CLI-agnostic, and only this much.

WHY THIS IS SHARED WHEN THE PARSERS ARE NOT. This card has now twice shipped a defect from putting
CLI-specific knowledge behind a CLI-agnostic name: one wrapper regex that was claude's, then a
per-CLI table whose kimi and grok rows were measured over tool output. The lesson is not "never
share" — it is that the seam belongs exactly where the CLIs genuinely agree.

They agree here. ``Turn`` is the COMPARISON SURFACE: the whole point of reading vendor files is to
put claude's stream and kimi's stream and the screen path's stream into one vocabulary so they can
be diffed. If each parser invented its own turn type, the CONTROL diff would be comparing shapes
rather than content.

They do NOT agree on how to get here, and none of that lives in this file. Which record type means
which owner, which payload key holds the text, which tool writes a file — all per-CLI, all in
``vendor_claude`` and ``vendor_kimi``, because that is where the two format-shaped bugs were.
"""
from __future__ import annotations

from dataclasses import dataclass

from .chain import ASSISTANT, OWNERS, USER

#: Owned output that never reaches a screen. Kept and marked rather than dropped — a consumer
#: rendering a transcript excludes them BY KIND, which it can only do because the kind survived.
#: ``think`` is kimi's word, ``thinking`` is claude's and ``thought`` is qwen's; all three are the
#: same thing and all three are listed rather than normalised, because renaming a vendor's own term
#: hides which file it came from when a diff disagrees.
#:
#: A VENDOR'S WORD MUST BE ADDED HERE WHEN ITS PARSER LANDS, and qwen's was not — its parser was
#: written, ran clean over all 143 files, and its 331 `thought` parts would have rendered as
#: ordinary assistant prose because this tuple had never heard of them. The parser's own test
#: caught it, which is the argument for asserting `hidden` rather than only the kind string.
#: `reasoning` is GROK's word, added at step 6. Its bodies are encrypted and only a plaintext
#: summary survives; rendering that summary as assistant prose is qwen's `thought` defect
#: with a different vendor's vocabulary — 331 thinking parts nearly shipped as replies there.
HIDDEN_KINDS = ("thinking", "think", "thought", "wrapper", "reasoning")


@dataclass(frozen=True)
class Turn:
    """One owned piece of a session, in stream order.

    ``kind`` is the VENDOR's own word for the shape. ``paths`` is first class because it is the
    surface the screen path guesses at — a tally row ``• Updated chain.py (+12 -3)`` is an
    inference about exactly this — and ``index`` points a disagreement at a record rather than
    describing it.
    """
    owner: str
    kind: str
    text: str
    index: int
    paths: tuple = ()

    @property
    def hidden(self) -> bool:
        return self.kind in HIDDEN_KINDS


def mapping(value) -> dict:
    """``value`` when it is a dict, ``{}`` otherwise — the ``x or {}`` idiom made type-safe.

    THE IDIOM CATCHES FALSY, NOT WRONG-TYPED. ``(rec.get("payload") or {}).get("type")`` is safe
    for None and for an EMPTY list, and raises AttributeError on a NON-empty one — which is why a
    first search for this finds nothing: the obvious probe uses ``[]``, and ``[]`` is falsy.

    It matters because of what it breaks. This module family's standing rule is that an unknown
    shape becomes a visible ``unknown`` turn — a leak is recoverable, a deletion is not — and the
    fail-safe covers unknown RECORD TYPES. It did not cover unknown VALUE TYPES: a record type
    nobody has seen becomes one visible row, while a value type nobody has seen raised out of
    ``turns()`` and took every OTHER pane's row out of the operator report with it. One odd record
    in one file, and the whole surface goes dark. That inverts the rule rather than bending it.

    Zero occurrences in today's corpus (26 kimi wire files, 120 claude files). The route to it is a
    vendor format change, which is precisely the scenario the fail-safe exists for.
    """
    return value if isinstance(value, dict) else {}


def sequence(value) -> list:
    """``value`` when it is a list or tuple, ``[]`` otherwise — and NEVER a bare ``str``.

    A string is a perfectly good iterable of one-character strings, so iterating one does not
    raise, it silently means something else. That exact confusion produced a confident wrong bind
    in ``vendor_binding`` — ``corroborated="stub-a"`` became the character set — and this is the
    same hazard at the parser's door.
    """
    return list(value) if isinstance(value, (list, tuple)) else []


def records(value) -> list:
    """The RECORDS door: any iterable of records, materialised — but never a bare ``str``/``bytes``.

    NOT ``sequence()``, and the difference is the whole point. ``sequence`` accepts only list and
    tuple, which is right at a PART-PAYLOAD door where a bare string must not be iterated as
    characters. At the records door an ITERATOR is a legitimate input — a caller streaming a large
    JSONL rather than holding it — and ``sequence`` silently turns one into an empty list, so the
    parser reports a clean EMPTY PARSE of a session it never read. Silent, no exception, and every
    census reconciles to zero.

    Measured on qwen: ``turns(recs)`` 64, ``turns(iter(recs))`` 0. It survived six commits, two of
    which edited that file, because nothing asserted the contract for it — kimi's parser had the
    same defect fixed at pass 106 and the assertion was written for kimi alone.

    A str/bytes is still refused: iterating one yields characters, which is the confusion this
    module family has already paid for at the payload door. A MAPPING is refused for exactly the
    same reason — iterating a dict yields its KEYS — and the first version of this door refused two
    of the three iterable-but-wrong types and let the third through. Handed one record where a list
    of records belongs, claude and kimi raised AttributeError (loud, recoverable) and qwen returned
    a clean EMPTY PARSE, which is the precise failure this door was built to eliminate, one type
    across. The asymmetry was the defect, not the likelihood of the caller error.
    """
    if isinstance(value, (str, bytes, bytearray, dict)):
        return []
    if hasattr(value, "keys"):          # any other Mapping — same reason, iterating yields keys
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    try:
        return list(value)
    except TypeError:
        return []


def conversation(turns) -> list:
    """The turns a transcript should RENDER: the two conversational owners, nothing hidden.

    This is the shape the screen path reconstructs from pixels and the one the CONTROL diff
    compares against. Tool calls, results and code are still in ``turns`` — excluded here because
    they are not conversation, which is the property ("zero tool/code rows in conversation") this
    card grades.
    """
    return [t for t in turns
            if t.owner in (USER, ASSISTANT) and not t.hidden and t.text.strip()]


def census(turns) -> dict:
    """Owner -> ``{"turns", "chars", "empty", "paths", "pathless"}``.

    IT REPORTS CONTENT, NOT JUST CLASSIFICATION. Counting turns alone once reported "code: 167" for
    an axis whose 167 entries were every one an empty string — a record had been classified and
    nothing extracted, and no number in that census could tell the two apart. ``empty`` answers it
    directly, and it is the sensitive instrument for "is this axis populated": emptying claude's
    code axis moves it from 5 to 249 while a chars-based budget moves under five points.

    ``pathless`` EXISTS BECAUSE ``empty`` WAS NOT ENOUGH, one axis later. Kimi's code turns all had
    text and 27 of 110 had no path, so the axis read fully populated while a quarter of it named no
    file — the same illusion as before, moved one column across. A code turn without a path is
    hollow for every purpose the code axis serves, and this is the number that says so.
    """
    counts = {owner: {"turns": 0, "chars": 0, "empty": 0, "paths": 0, "pathless": 0}
              for owner in OWNERS}
    for turn in turns:
        row = counts[turn.owner]
        row["turns"] += 1
        row["chars"] += len(turn.text)
        row["empty"] += 0 if turn.text else 1
        row["paths"] += len(turn.paths)
        row["pathless"] += 0 if turn.paths else 1
    return counts

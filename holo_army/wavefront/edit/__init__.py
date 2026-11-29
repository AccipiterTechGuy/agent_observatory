"""The SEARCH/REPLACE edit engine — the reliability core (HA-0.5).

A clean rewrite of the editblock approach proven by aider (Apache-2.0) — learned-from, not copied:
a tolerant sentinel scanner (``blocks``), a cheapest-first apply cascade (``apply``), and a precise
"did you mean" recovery with ambiguity/no-op guard rails (``recover``). The deliberate bias is
**precision over a wrong-location edit**: there is NO silent edit-distance match.
"""
from .apply import ApplyResult, apply_edit
from .blocks import EditBlock, find_blocks
from .recover import find_similar_lines, recovery_message

__all__ = [
    "ApplyResult",
    "apply_edit",
    "EditBlock",
    "find_blocks",
    "find_similar_lines",
    "recovery_message",
]

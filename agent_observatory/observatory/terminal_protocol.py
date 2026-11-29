"""Terminal-control residue shared by composer and visual-state readers.

Antigravity 1.1.14 enables kitty keyboard mode with sequences such as
``ESC[>4;2m ESC[=1;1u``.  pyte understands the first private CSI but can paint
the latter as bare repeated ``1;1u`` fragments.  They are terminal protocol,
not user text and not screen activity.
"""
from __future__ import annotations

import re


# Match protocol SHAPES, including CSI with its ESC already stripped and the repeated bare
# ``N;Nu`` runs the renderer leaves behind.  Two or more bare reports are required so ordinary
# prose containing one version-like token is unchanged.
_KEYBOARD_RESIDUE_RE = re.compile(
    r"(?:\x1b)?\[(?:>|=)\d+(?:;\d+)+(?:m|u)"
)
_WRAPPED_KEYBOARD_REPORT_RE = re.compile(r"[0-9;u\r\n]{8,}")


def strip_keyboard_residue(text: str, *, preserve_newlines: bool = False) -> str:
    """Remove rendered keyboard-protocol controls from terminal-derived text.

    ``preserve_newlines`` is for full-screen parsers: grid-wrapped reports span rows, but
    removing the report must not glue the user row before it onto genuine assistant prose after
    it.  Composer/state callers retain the historical fully-empty result by default.
    """
    cleaned = _KEYBOARD_RESIDUE_RE.sub("", str(text or ""))

    def _drop_report(match: re.Match[str]) -> str:
        fragment = match.group(0)
        # Grid wrapping can split one ``1;1u`` report at ANY column, including between ``;`` and
        # its final digit.  A long digits/semicolon/u-only fragment with repeated separators and
        # terminators is that report stream.  Preserve shorter/version-like prose fragments.
        if fragment.count("u") >= 2 and fragment.count(";") >= 2:
            if preserve_newlines:
                return "".join(ch for ch in fragment if ch in "\r\n")
            return ""
        return fragment

    return _WRAPPED_KEYBOARD_REPORT_RE.sub(_drop_report, cleaned)

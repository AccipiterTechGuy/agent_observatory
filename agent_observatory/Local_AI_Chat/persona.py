"""Idea-baker persona I/O — read/write the VERBATIM system prompt fed to the local
LLM on the ``/talk`` local side (HOLY_CENTER_PLAN §A2-1 / §B-1).

``system_prompt.md`` in this folder is the built-in default. It is authored for
humans (it has a leading HTML comment + prose), but only the text BETWEEN the two
``====`` markers is meant to reach the model verbatim. User edits are stored as a
single local override in ``system_prompt.local.md`` so saving changes never destroys
the default. This module owns that contract:

  * :func:`load_persona` returns exactly the verbatim block (what the chat route
    injects as the system message, loaded fresh each session so edits take effect);
  * :func:`load_default_persona` returns the immutable built-in block;
  * :func:`save_persona` writes the active local override, leaving the default intact.

It only ever writes ``system_prompt.local.md`` in THIS package (the path is fixed
here, never taken from a caller), so the editable "System prompt" panel cannot be
turned into an arbitrary-file write.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from common import atomic as _atomic

__all__ = [
    "PROMPT_PATH",
    "OVERRIDE_PATH",
    "START_MARKER",
    "END_MARKER",
    "PersonaError",
    "load_persona",
    "load_default_persona",
    "save_persona",
    "restore_default_persona",
]

#: The tracked, built-in default — fixed, never caller-supplied or UI-written.
PROMPT_PATH = Path(__file__).resolve().parent / "system_prompt.md"

#: The one user-editable local override — fixed, never caller-supplied.
OVERRIDE_PATH = Path(__file__).resolve().parent / "system_prompt.local.md"

#: Verbatim-block fences. Extraction/rewrite key off these exact lines.
START_MARKER = "============================ SYSTEM PROMPT (verbatim) ============================"
END_MARKER = "========================== END SYSTEM PROMPT (verbatim) ========================="


class PersonaError(ValueError):
    """Raised when the prompt file is missing its verbatim markers or unreadable."""


def _split_on_markers(text: str) -> tuple[str, str, str]:
    """Return (head, body, tail) around the verbatim block.

    ``head`` ends with the START marker line; ``tail`` begins with the END marker
    line; ``body`` is the text between them. Raises :class:`PersonaError` if either
    marker is absent or out of order.
    """
    start = text.find(START_MARKER)
    if start < 0:
        raise PersonaError("system_prompt.md is missing the START verbatim marker")
    body_start = start + len(START_MARKER)
    end = text.find(END_MARKER, body_start)
    if end < 0:
        raise PersonaError("system_prompt.md is missing the END verbatim marker")
    head = text[:body_start]
    body = text[body_start:end]
    tail = text[end:]
    return head, body, tail


def load_persona() -> str:
    """Return the saved local override, or the built-in default when none exists.

    Read fresh on every call so an edit via :func:`save_persona` (or a hand-edit of
    the local override) reaches the next chat session with no restart.
    """
    if OVERRIDE_PATH.exists():
        override = OVERRIDE_PATH.read_text(encoding="utf-8").strip()
        if not override:
            raise PersonaError("system_prompt.local.md must not be empty")
        return override
    return load_default_persona()


def load_default_persona() -> str:
    """Return the built-in persona block without consulting the local override."""
    text = PROMPT_PATH.read_text(encoding="utf-8")
    _, body, _ = _split_on_markers(text)
    return body.strip()


def save_persona(new_body: str) -> str:
    """Persist ``new_body`` as the active local override; keep the default intact."""
    if not isinstance(new_body, str):
        raise PersonaError(f"persona must be a string, got {type(new_body).__name__}")
    cleaned = new_body.strip()
    if not cleaned:
        raise PersonaError("persona text must not be empty")
    # TALK-09: encode FIRST — a lone UTF-16 surrogate used to fail inside write_text AFTER it had
    # truncated the file, leaving an empty persona (the baker then ran with none) and a 500.
    try:
        data = f"{cleaned}\n".encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PersonaError(
            "persona contains a character that cannot be saved (an unpaired surrogate)") from exc
    # temp file + os.replace: the old persona stays whole until the new one is fully written
    OVERRIDE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".system_prompt.", dir=str(OVERRIDE_PATH.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        _atomic.replace(tmp, OVERRIDE_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return cleaned


def restore_default_persona() -> str:
    """Make the built-in default active by removing any saved local override."""
    default = load_default_persona()
    OVERRIDE_PATH.unlink(missing_ok=True)
    return default

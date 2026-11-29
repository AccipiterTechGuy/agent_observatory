"""Holy Center service layer — the thin seam the observatory app calls into for the
local-LLM's editable persona (the /talk system prompt).

Post-BAKER→TRAIN (M3, the EXCISION): the cooked-plans list, the /plan review desk, the
STAMP/seal gate, and the launch preview all went out with the stamp/plan legacy — the
baker now ships an idea onto the Crew Train by CALLING ``tools.inject_train_card`` and
stops at DESIGNING (see ``Local_AI_Chat/BAKER_TO_TRAIN_MIGRATION.md``). What
SURVIVES here is the chat/completion side: the editable idea-baker persona and the
assembled /talk system prompt.

The observatory app (``app.py``) is a strictly read-only ASGI surface — a startup
self-check forbids it from mutating the filesystem — so the one write left (saving the
persona) lives HERE, in the local-LLM's own capability folder, and ``app.py`` only ever
calls these functions (glue, never logic). Every entry point returns a plain JSON-able
dict (``{"ok": bool, ...}``) so the routes stay one-liners.
"""

from __future__ import annotations

from pathlib import Path

from Local_AI_Chat import persona

__all__ = [
    "get_persona",
    "get_default_persona",
    "set_persona",
    "restore_default_persona",
    "load_baker_prompt",
    "load_talk_prompt",
]

#: Worked few-shot tool examples, concatenated onto the persona in NAME ORDER at session
#: start when present. The stamp-flow example set was removed with the legacy (M3); this
#: mechanism is retained so a future example file drops in with zero code change — an
#: absent/empty folder simply contributes nothing.
EXAMPLES_DIR = Path(__file__).resolve().parent / "examples"


# --- the editable idea-baker persona --------------------------------------

def get_persona() -> dict:
    """Return the active baker prompt (local override or built-in default)."""
    try:
        return {"ok": True, "text": persona.load_persona()}
    except (persona.PersonaError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def get_default_persona() -> dict:
    """Return the built-in baker prompt without consulting the local override."""
    try:
        return {"ok": True, "text": persona.load_default_persona()}
    except (persona.PersonaError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def set_persona(text: str) -> dict:
    """Persist the active local override without modifying the built-in default."""
    try:
        saved = persona.save_persona(text)
    except (persona.PersonaError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "text": saved}


def restore_default_persona() -> dict:
    """Replace the active saved prompt with the built-in default."""
    try:
        restored = persona.restore_default_persona()
    except (persona.PersonaError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "text": restored}


def load_baker_prompt() -> str:
    """The persona text to inject as the system message on the ``/talk`` local side.

    Loaded fresh each call (so edits take effect next session). Returns an empty
    string if the file is somehow unreadable — the chat still works, just without
    the persona, rather than 500-ing.
    """
    try:
        return persona.load_persona()
    except (persona.PersonaError, OSError):
        return ""


def _load_examples() -> list[str]:
    """Read every ``examples/*.md`` body in NAME order (skip empties/unreadables).

    Returns ``[]`` when the folder is absent or empty (the state after M3 removed the
    stamp-flow examples) — the assembled prompt is then just the persona."""
    try:
        files = sorted(EXAMPLES_DIR.glob("*.md"))
    except OSError:
        return []
    out: list[str] = []
    for f in files:
        try:
            body = f.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if body:
            out.append(body)
    return out


def load_talk_prompt() -> str:
    """Assemble the FULL /talk local system prompt: persona (+ any worked tool examples).

    ``system_prompt.md`` (persona + tool rules) followed by ``examples/*.md`` concatenated
    in name order when any are present. Assembled FRESH per session so editing the persona
    OR an example file takes effect on the next turn with no restart. Small local models
    follow worked examples far better than a bare schema, so any examples are part of the
    authoritative system prompt, not the chat history.
    """
    parts: list[str] = []
    baker = load_baker_prompt()
    if baker:
        parts.append(baker)
    examples = _load_examples()
    if examples:
        parts.append(
            "# Worked tool examples — follow these patterns exactly\n\n"
            "Each example shows the user, your tool call, the tool result you get "
            "back, and the good reply. Copy the SHAPE, not the exact words."
        )
        parts.extend(examples)
    return "\n\n---\n\n".join(parts)

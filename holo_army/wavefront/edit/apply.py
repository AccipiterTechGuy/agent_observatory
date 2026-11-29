"""The cheapest-first apply cascade (HA-0.5).

Given a file's content and a (SEARCH, REPLACE) pair, try to place the edit, cheapest tier first:

  1. ``exact``       — the SEARCH lines appear verbatim as a contiguous line block.
  2. ``whitespace``  — the same lines, but the model added/dropped a *uniform* leading indent.
  3. ``drop_blank``  — the model prepended a spurious blank line to SEARCH; drop it and retry 1-2.
  4. ``dotdotdot``   — SEARCH/REPLACE use ``...`` lines to elide unchanged middle content.

Guard rails (precision over a wrong-location edit — the aider bias):
  * **no-op**    — SEARCH == REPLACE → refuse (nothing to do).
  * **ambiguous**— SEARCH matches >1 location exactly → refuse (we will not guess which).
  * **miss**     — no tier matched → refuse and hand back to ``recover`` for a "did you mean".

There is deliberately **no** silent fuzzy/edit-distance replacement: a near-miss becomes a teaching
recovery message (which drives the reflection loop), never a guessed edit.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_DOTS = re.compile(r"^\s*\.\.\.\s*$")


@dataclass
class ApplyResult:
    ok: bool
    new_content: str | None = None
    tier: str | None = None      # exact | whitespace | drop_blank | dotdotdot
    status: str = "applied"      # applied | noop | ambiguous | miss
    reason: str = ""             # teaching message on failure


def _ends_nl(s: str) -> bool:
    return s == "" or s.endswith("\n")


def apply_edit(content: str, search: str, replace: str) -> ApplyResult:
    # --- guard: no-op (compared on normalized trailing newline) ---
    if _norm(search) == _norm(replace):
        return ApplyResult(False, status="noop",
                           reason="error: SEARCH and REPLACE are identical — nothing to change (no-op).")

    had_final_nl = _ends_nl(content)
    c, s, r = _norm(content), _norm(search), _norm(replace)

    # empty SEARCH: append/insert REPLACE (create-or-append semantics)
    if s == "":
        new = r if c == "" else c + r
        return _finish(new, "exact", had_final_nl)

    cl, sl, rl = _lines(c), _lines(s), _lines(r)

    # --- tier 1: exact line-block (with the ambiguity guard) ---
    matches = _exact_matches(cl, sl)
    if len(matches) > 1:
        return ApplyResult(
            False, status="ambiguous",
            reason=(f"error: SEARCH matches {len(matches)} locations — it is ambiguous. Add more "
                    f"surrounding context so it matches exactly one place."),
        )
    if len(matches) == 1:
        i = matches[0]
        return _finish("".join(cl[:i] + rl + cl[i + len(sl):]), "exact", had_final_nl)

    # --- tier 2: uniform-leading-whitespace drift ---
    ws = _whitespace_match(cl, sl, rl)
    if ws is not None:
        return _finish(ws, "whitespace", had_final_nl)

    # --- tier 3: drop a spurious leading blank line from SEARCH, retry 1-2 ---
    if len(sl) > 1 and sl[0].strip() == "":
        sl2 = sl[1:]
        m2 = _exact_matches(cl, sl2)
        if len(m2) == 1:
            i = m2[0]
            return _finish("".join(cl[:i] + rl + cl[i + len(sl2):]), "drop_blank", had_final_nl)
        ws2 = _whitespace_match(cl, sl2, rl)
        if ws2 is not None:
            return _finish(ws2, "drop_blank", had_final_nl)

    # --- tier 4: ...-elision ---
    dd = _try_dotdotdots(c, s, r)
    if dd is not None:
        return _finish(dd, "dotdotdot", had_final_nl)

    return ApplyResult(False, status="miss",
                       reason="error: SEARCH block not found in the file.")


# --------------------------------------------------------------------------- helpers
def _norm(s: str) -> str:
    return s if _ends_nl(s) else s + "\n"


def _lines(s: str) -> list[str]:
    return s.splitlines(keepends=True)


def _finish(new_norm: str, tier: str, had_final_nl: bool) -> ApplyResult:
    out = new_norm if had_final_nl else new_norm[:-1] if new_norm.endswith("\n") else new_norm
    return ApplyResult(True, new_content=out, tier=tier, status="applied")


def _exact_matches(cl: list[str], sl: list[str]) -> list[int]:
    n = len(sl)
    return [i for i in range(len(cl) - n + 1) if cl[i:i + n] == sl]


def _match_but_for_leading_ws(window: list[str], part: list[str]) -> str | None:
    """If `window` equals `part` except for ONE constant leading-whitespace prefix, return that
    prefix; else None. Blank lines are ignored for the offset calculation."""
    if any(w.lstrip() != p.lstrip() for w, p in zip(window, part)):
        return None
    offsets = {w[: len(w) - len(p)] for w, p in zip(window, part) if w.strip()}
    if len(offsets) != 1:
        return None
    prefix = offsets.pop()
    return prefix if prefix == prefix.replace("\n", "") and prefix.strip("\t ") == "" else None


def _whitespace_match(cl: list[str], sl: list[str], rl: list[str]) -> str | None:
    # Outdent SEARCH and REPLACE by the largest common leading whitespace they share.
    leading = [len(x) - len(x.lstrip()) for x in (sl + rl) if x.strip()]
    if leading and min(leading):
        cut = min(leading)
        sl = [x[cut:] if x.strip() else x for x in sl]
        rl = [x[cut:] if x.strip() else x for x in rl]
    n = len(sl)
    for i in range(len(cl) - n + 1):
        add = _match_but_for_leading_ws(cl[i:i + n], sl)
        if add is None:
            continue
        reindented = [add + x if x.strip() else x for x in rl]
        return "".join(cl[:i] + reindented + cl[i + n:])
    return None


def _try_dotdotdots(content: str, search: str, replace: str) -> str | None:
    s_parts = re.split(r"(?m)^\s*\.\.\.\s*$\n?", search)
    r_parts = re.split(r"(?m)^\s*\.\.\.\s*$\n?", replace)
    if len(s_parts) == 1 or len(s_parts) != len(r_parts):
        return None  # no `...` present, or unbalanced — this tier does not apply
    out = content
    for sp, rp in zip(s_parts, r_parts):
        if sp == "" and rp == "":
            continue
        if sp == "":  # pure insertion across an elision is unsupported here
            return None
        if out.count(sp) != 1:
            return None  # must be unambiguous to be safe
        out = out.replace(sp, rp, 1)
    return out

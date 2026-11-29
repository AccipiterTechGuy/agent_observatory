"""Recovery for a SEARCH that did not land: a precise "did you mean" teaching message.

On a total miss we never guess — we surface the actual lines in the file nearest to what the model
quoted (difflib), so the next turn can copy the real text. This string feeds the reflection loop
(HA-0.2): a near-miss becomes a self-correction, not a wrong edit.
"""
from __future__ import annotations

from difflib import SequenceMatcher


def find_similar_lines(search: str, content: str, k: int = 3, threshold: float = 0.6) -> list[str]:
    """Return up to `k` lines from `content` most similar to the SEARCH block.

    First try to locate the best contiguous window the size of the SEARCH block (so the lines are
    returned in their real order); fall back to the per-line nearest matches on a weak window match.
    """
    content_lines = [ln for ln in content.splitlines() if ln.strip()]
    search_lines = [ln for ln in search.splitlines() if ln.strip()]
    if not content_lines or not search_lines:
        return []

    n = len(search_lines)
    best_ratio, best_i = 0.0, None
    for i in range(0, max(1, len(content_lines) - n + 1)):
        window = content_lines[i:i + n]
        ratio = SequenceMatcher(None, search_lines, window).ratio()
        if ratio > best_ratio:
            best_ratio, best_i = ratio, i

    if best_i is not None and best_ratio >= threshold:
        return content_lines[best_i:best_i + n][:k]

    # Weak window match → per-line nearest to the most specific (longest) SEARCH line.
    ref = max(search_lines, key=lambda ln: len(ln.strip()))
    scored = sorted(content_lines, key=lambda ln: SequenceMatcher(None, ref, ln).ratio(), reverse=True)
    return scored[:k]


def recovery_message(path: str, search: str, content: str) -> str:
    near = find_similar_lines(search, content)
    lines = [f"error: SEARCH block not found in {path}."]
    if near:
        lines.append("Did you mean one of these actual lines from the file?")
        lines.extend(f"    {ln}" for ln in near)
    lines.append("Re-read the file and copy the exact text you want to change, then try again.")
    return "\n".join(lines)

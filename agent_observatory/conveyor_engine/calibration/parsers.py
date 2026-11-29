"""calibration/parsers.py — the PURE per-CLI picker PARSERS (a captured screen → a switch surface).

Split out of the single-file ``calibration.py`` (2026-07-18): this half is everything that can be
proved by a FIXTURE. Not one function here touches a pane, a transport, a clock or the store — hand
it the text a CLI rendered and it returns the parsed models/efforts, or raises ``ValueError`` when
the structure isn't there. The other half — the conversations with a live TUI — lives in
:mod:`conveyor_engine.calibration.probes`.

THE PICKERS ARE NOT GENERICIZED, ON PURPOSE. claude's numbered rows, codex's two-stage picker,
qwen's scrolling 10-of-25 window, grok's padded completion, opencode's provider-grouped modal and
hermes's two-level provider walk are genuinely DIFFERENT protocols; the shared helpers below
(:func:`_picker_rows`, :func:`_numbered_option`, the effort vocabulary) are the parts that really
are common, and a wider "one parser" would only be a per-CLI switch statement wearing a shared name.

Parsers match STRUCTURE (headers + keyboard-hint boundaries), never bare tokens that could be a
stray reply — the antigravity transcript-leak lesson. Fixtures for every one of them live in
``tests/fixtures/calibration/`` (real captures, not hand-written chrome).
"""
from __future__ import annotations

import re
from typing import Optional


#: Canonical effort ORDER — the union across a CLI's models is sorted by this so a flat efforts
#: list is always low→…→ultra regardless of which model contributed which level.
# ``ultracode`` was claude's sixth slider position; 2.1.294 renders it as a
# separate Tab toggle. Keep the legacy slug and record today's control provenance.
# The vocabulary is CLOSED on purpose — the parser only accepts a slider row whose
# tokens ALL map into this list, which is what stops a prose line being read as efforts — so a new
# upstream tier lands here (with a fixture) rather than being papered over by a loose match.
_EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max", "ultra", "ultracode"]

#: A picker may render an effort as a human LABEL ("Extra high") rather than its slug ("xhigh").
#: This maps the labels we know back to slugs; an unmapped label is lower-cased and kept as-is.
_EFFORT_LABEL_TO_SLUG = {
    "low": "low", "medium": "medium", "high": "high",
    "extra high": "xhigh", "extrahigh": "xhigh", "xhigh": "xhigh",
    "max": "max", "maximum": "max", "ultra": "ultra",
    "ultracode": "ultracode", "ultra code": "ultracode",
}
def _sort_efforts(values) -> list:
    """Dedupe + order effort slugs by :data:`_EFFORT_ORDER` (unknowns appended, first-seen order)."""
    seen = []
    for v in values:
        s = str(v).strip().lower()
        if s and s not in seen:
            seen.append(s)
    known = [e for e in _EFFORT_ORDER if e in seen]
    extra = [e for e in seen if e not in _EFFORT_ORDER]
    return known + extra


def _dedupe(values) -> list:
    """Preserve first-seen order, drop blanks/duplicates (str-coerced)."""
    out = []
    for v in values:
        s = str(v).strip()
        if s and s not in out:
            out.append(s)
    return out


#: Picker captures carry terminal colour/control escapes — strip them before matching structure.
_ESC_RE = re.compile(r"\x1b\[[\d;?]*[A-Za-z]")


def _strip_ansi(text: str) -> str:
    return _ESC_RE.sub("", str(text or ""))
# ============================================================ per-CLI PARSERS (pure/fixture-tested)
# Each takes a RAW picker capture and returns the parsed
# switch surface, or raises ValueError when the structure isn't there (→ the orchestrator records
# an error + keeps the old list). Parsers match STRUCTURE (headers + keyboard-hint boundaries),
# never bare tokens that could be a stray reply — the antigravity transcript-leak lesson.

def _picker_rows(screen: str, *, header_re: str, footer_re: str) -> list:
    """Rows of an OPEN picker between its header line and its footer/hint line.

    ``header_re`` matches the picker title (e.g. ``Select Model``); ``footer_re`` matches the
    first keyboard-hint / blank-boundary line AFTER the header that ends the option block. Returns
    the raw row strings (blank lines dropped). Raises ``ValueError`` if the header never appears —
    the caller must NOT invent a list from a screen that isn't the picker.
    """
    lines = str(screen or "").splitlines()
    hdr = re.compile(header_re, re.I)
    ftr = re.compile(footer_re, re.I)
    i0 = next((i for i, l in enumerate(lines) if hdr.search(l)), None)
    if i0 is None:
        raise ValueError(f"picker header /{header_re}/ not found in capture")
    rows = []
    for ln in lines[i0 + 1:]:
        if ftr.search(ln):
            break
        if ln.strip():
            rows.append(ln)
    return rows


def _numbered_option(line: str, *, cursor="❯›>*") -> str:
    """The label of a ``[cursor] N. <Label>  <desc>`` option row → ``<Label>`` (desc dropped).

    The label is the run before the first 2-space gap to the description; the ``N.`` list number
    and any leading cursor glyph are stripped. Returns ``""`` for a non-option row.
    """
    body = line.strip().lstrip(cursor + " ").strip()
    m = re.match(r"^\d+[.)]\s*(.*)$", body)
    if not m:
        return ""
    label = re.split(r"\s{2,}", m.group(1).strip())[0]
    return label.strip()


def _label_to_effort(label: str) -> str:
    """A picker's effort row label -> an effort slug.

    Three shapes of noise are stripped before the lookup, all of them real:
    the marker a CLI paints on the row it is currently using (claude/codex say
    ``(current)``, grok says ``(active)``), and grok's trailing noun — its rows
    read ``Extra High Effort``, not ``Extra high``. Stripping the trailing
    ``effort`` is anchored at the END on purpose: a description row like
    ``Highest effort and reasoning level`` must stay unmapped so
    :func:`_known_efforts` still drops it as prose.
    """
    key = re.sub(r"\((?:default|current|recommended|active|selected)\)", "", str(label)).strip().lower()
    key = re.sub(r"\s*\beffort\b\s*$", "", key).strip()
    return _EFFORT_LABEL_TO_SLUG.get(key, key)


def _known_efforts(labels) -> list:
    """Map picker labels → effort slugs, KEEPING only the closed effort vocabulary (canonical order).

    Efforts are a fixed set (low…ultra), so a row that doesn't map to one is noise — a description
    line, a footer — and is dropped. This is what stops a stray prose row from polluting the list
    (the antigravity transcript-leak lesson, applied to the effort axis)."""
    mapped = [_label_to_effort(l) for l in labels]
    return _sort_efforts(e for e in mapped if e in _EFFORT_ORDER)


def _model_label_to_slug(label: str) -> str:
    """A model picker label → its ``/model`` slug: first word, lower-cased, parens stripped.

    e.g. ``Opus (default)`` → ``opus``, ``Sonnet`` → ``sonnet``. Multi-word product names keep
    only the first token, which is the switch slug claude/grok accept inline.
    """
    label = re.sub(r"\((?:default|current|recommended)\)", "", str(label)).strip()
    return label.split()[0].lower() if label.split() else ""


# ---- claude -----------------------------------------------------------------------------------
#: claude's ``/model`` picker leads with a ``Default (recommended)`` meta-row — that's "use the
#: account default", NOT a switch slug, so it is dropped (the stored list is the named models only).
_CLAUDE_MODEL_SKIP = {"default"}


def parse_claude_model_picker(screen: str) -> list:  # TRAIN-MODULE: claude /model picker parse
    """Model slugs from claude's ``/model`` picker (LIVE-captured 2026-07-10).

    Real chrome: header ``Select model`` · a subtitle · numbered rows ``N. <Name>  <family> · <desc>``
    (row 1 is ``Default (recommended)``, dropped) · a per-model effort line · a ``Use /fast…`` line ·
    the ``Enter to set…· Esc to cancel`` footer. We take the first-token slug of each numbered row.
    """
    rows = _picker_rows(screen, header_re=r"Select\s+model",
                        footer_re=r"(Esc to cancel|Enter to set|↑|↓|to (cancel|confirm|select))")
    slugs = [_model_label_to_slug(_numbered_option(r)) for r in rows]
    slugs = _dedupe(s for s in slugs if s and s not in _CLAUDE_MODEL_SKIP)
    if not slugs:
        raise ValueError("claude /model picker had no parseable option rows")
    return slugs


def parse_claude_effort_picker(screen: str) -> list:  # TRAIN-MODULE: claude /effort picker parse
    """Effort slugs from claude's ``/effort`` picker (LIVE-captured 2026-07-10).

    Real chrome is a HORIZONTAL SLIDER, not numbered rows: an ``Effort`` header, a ``Faster … Smarter``
    caption, a slider bar, then ONE line of space-separated slugs ``low medium high xhigh max
    ultracode``, then a ``←/→ to adjust · Enter to confirm · Esc to cancel`` footer. We find the row
    whose tokens are ALL known efforts — that is the slug line — and read it left→right (never a
    stray prose line).

    The all-tokens rule is what makes the caption under the slider (``xhigh + workflows``, the
    ultracode hint) unreadable as efforts — and it is also why a NEW upstream tier fails the parse
    loudly instead of silently: ``ultracode`` shipped after the 2026-07-10 capture and broke this
    with "slider row (all-effort tokens) not found" until it was added to the vocabulary.

    2.1.294 renders Ultracode as a separate off/on control beside the slider.
    Its Tab hint shares the label line. That exact hint is excluded from the
    slider parse and the capability is added only when its toggle is present.
    """
    lines = _strip_ansi(screen).splitlines()
    if not any(re.search(r"\bEffort\b", l) for l in lines):
        raise ValueError("claude /effort screen has no 'Effort' header")
    for line in lines:
        # 2.1.294 puts a SECOND control beside the slider: "Tab to toggle"
        # shares the label line, while "Ultracode off/on" is on the bar line.
        # Only that keyboard hint is removed; unknown slider labels still fail.
        slider = re.split(r"\s{2,}Tab\s+to\s+toggle\b", line, flags=re.I)[0]
        toks = slider.split()
        mapped = [_label_to_effort(t) for t in toks]
        if len(toks) >= 2 and all(m in _EFFORT_ORDER for m in mapped):
            if claude_ultracode_toggle(screen):
                mapped.append("ultracode")
            return _sort_efforts(mapped)
    raise ValueError("claude /effort slider row (all-effort tokens) not found")


def claude_ultracode_toggle(screen: str) -> bool:
    """The separate control, not the legacy sixth slider stop or a prose mention."""
    text = _strip_ansi(screen)
    return bool(re.search(r"\bUltracode\s+(?:off|on)\b", text, re.I)
                and re.search(r"\bTab\s+to\s+toggle\b", text, re.I))


# ---- codex (PANE: the combined "Select Model and Effort" picker) -------------------------------
# LIVE-CAPTURED 2026-07-11 (tests/fixtures/calibration/codex_model.txt + codex_effort.txt). Codex has
# no `/effort` command: bare `/model` opens ONE picker in TWO stages —
#   stage 1  "Select Model and Effort"          rows: `› 1. gpt-5.6-sol (current)  <desc>`
#   stage 2  "Select Reasoning Level for <slug>" rows: `› 3. High (current)        <desc>`
# Enter on a stage-1 row OPENS that model's stage 2; Esc goes BACK (nothing is committed until Enter
# on stage 2, which the probe never presses). Stage 2 is what makes the pane probe as good as the
# retired `codex debug models` JSON: the reasoning levels are PER MODEL (only sol/terra offer
# `ultra`), and that map is load-bearing — train_store validates a card's effort against it and
# train.js narrows the selector with it. So the probe WALKS every model's stage 2 (see
# :func:`_probe_codex`); a first-screen-only parse would hand gpt-5.4-mini an `ultra` it does not
# have, which is a FABRICATED capability wearing a success stamp.
_CODEX_FOOTER_RE = r"(Press enter to confirm|esc to go back)"


def _codex_label_to_slug(label: str) -> str:  # TRAIN-MODULE: codex picker label -> slug
    """A codex picker label (its catalog ``display_name``) -> the model slug.

    Codex paints the DISPLAY NAME, not the slug. Up to codex 0.156 every display name was the slug
    title-cased (``GPT-6-Sol`` -> ``gpt-6-sol``), so "first word, lower-cased" happened to work.
    ``GPT-6.1 Terra`` (2026-11, slug ``gpt-6.1-terra``) is the first with a SPACE; the first-word
    rule filed it as ``gpt-6.1``, a model that does not exist. So: the whole label, markers
    stripped, lower-cased, whitespace runs joined with ``-`` — which is the catalog's rule for all
    eight visible models (``codex debug models``: slug == display_name.lower().replace(" ", "-")).
    Not shared with :func:`_model_label_to_slug`: claude's ``Opus (1M context)`` must stay ``opus``.
    """
    label = re.sub(r"\((?:default|current|recommended)\)", "", str(label)).strip()
    return "-".join(label.lower().split())


def _codex_model_rows(screen: str) -> list:  # TRAIN-MODULE: codex /model stage-1 rows
    """``[(slug, is_cursor)]`` from codex's open "Select Model and Effort" picker.

    The cursor flag is what the model WALK navigates by (never a move count — a miscount reads the
    wrong model's reasoning levels). Raises ``ValueError`` if the picker header isn't on screen.
    """
    rows = _picker_rows(screen, header_re=r"Select\s+Model\s+and\s+Effort",
                        footer_re=_CODEX_FOOTER_RE)
    out = []
    for ln in rows:
        slug = _codex_label_to_slug(_numbered_option(ln))
        if slug:
            out.append((slug, ln.strip().startswith(("›", ">", "❯"))))
    return out


def parse_codex_model_picker(screen: str) -> list:  # TRAIN-MODULE: codex /model picker parse
    """Model slugs from codex's stage-1 picker, in catalog order.

    The subtitle ("Access legacy models by running codex -m …") is not a numbered row, so it drops
    out; ``(current)`` is stripped off the highlighted row's slug.
    """
    slugs = _dedupe(s for s, _c in _codex_model_rows(screen))
    if not slugs:
        raise ValueError("codex 'Select Model and Effort' picker had no parseable option rows")
    return slugs


def parse_codex_reasoning_picker(screen: str) -> dict:  # TRAIN-MODULE: codex reasoning-stage parse
    """``{model, efforts}`` from codex's stage-2 "Select Reasoning Level for <slug>" screen.

    The header NAMES the model whose levels these are, so the screen is SELF-IDENTIFYING: the probe
    reads the model out of the header rather than trusting where it thinks it navigated to. That is
    the guard against silently filing one model's efforts under another's name.

    Labels map through :data:`_EFFORT_LABEL_TO_SLUG` (``Extra high`` → ``xhigh``), and only the
    closed effort vocabulary survives — a description row can never become an "effort".
    """
    # The name runs to the end of the header line (or a 2-space gap): ``for GPT-6.1 Terra``.
    m = re.search(r"Select[ \t]+Reasoning[ \t]+Level[ \t]+for[ \t]+(\S+(?:[ \t]\S+)*)",
                  str(screen or ""), re.I)
    if not m:
        raise ValueError("codex 'Select Reasoning Level for <model>' header not found in capture")
    # Same slug rule as stage 1: codex 0.156 draws both stages title-cased (``GPT-6-Sol``).
    model = _codex_label_to_slug(m.group(1))
    rows = _picker_rows(screen, header_re=r"Select\s+Reasoning\s+Level", footer_re=_CODEX_FOOTER_RE)
    efforts = _known_efforts(_numbered_option(r) for r in rows)
    if not efforts:
        raise ValueError(f"codex reasoning picker for {model!r} had no parseable effort rows")
    return {"model": model, "efforts": efforts}


# ---- grok (PANE: /model completion catalog) ---------------------------------------------------
def _grok_row_bodies(lines, *, what: str) -> list:  # TRAIN-MODULE: grok bounded-row-block extract
    """The row bodies between grok's last two rule lines, cursor marker stripped.

    Grok draws both of its picker stages the same way — a block of rows fenced by ``───`` rules,
    with the row count written into the top rule (``────4─``), so digits are structural chrome
    here, not prose. One extractor serves both stages; the stages differ only in what their rows
    MEAN, which is the caller's business.
    """
    separators = [i for i, ln in enumerate(lines)
                  if ln.count("\u2500") >= 8 and re.fullmatch(r"[\u2500\s\d]+", ln)]
    if len(separators) < 2:
        raise ValueError(f"grok {what} had no bounded row block")
    return [ln.strip().lstrip("\u276f\u203a>").strip()
            for ln in lines[separators[-2] + 1:separators[-1]] if ln.strip()]


#: Grok marks the row it is currently on. Stage 1 says ``(current)``, stage 2 says ``(active)``.
#: Both are the same thing and both double as a LABEL BOUNDARY — see :func:`_grok_split_row`.
_GROK_ACTIVE_RE = re.compile(r"\((?:current|active)\)")


def _grok_split_row(body: str) -> tuple:  # TRAIN-MODULE: grok row label/description split
    """``(label, description)`` from one grok picker row, either shape.

    Grok pads most rows into a ``label<2+ spaces>description`` table but writes the CURRENT row
    with a single space before its description, so a padded-gap split alone swallows that row
    whole — which is how stage 2's active effort went missing while its three siblings parsed.
    The marker is therefore the fallback boundary, exactly as stage 1 has always treated
    ``(current)``.
    """
    marker = _GROK_ACTIVE_RE.search(body)
    padded = re.search(r"(?<=\S)\s{2,}(?=\S)", body)
    if padded and (not marker or padded.start() > marker.end()):
        return (_GROK_ACTIVE_RE.sub("", body[:padded.start()]).strip(), body[padded.end():].strip())
    if marker:
        return (body[:marker.start()].strip(), body[marker.end():].strip())
    return (body.strip(), "")


def parse_grok_effort_picker(screen: str) -> list:  # TRAIN-MODULE: grok effort-stage parse
    """Effort slugs from grok's SECOND stage — the list shown once a model is chosen.

    Live 2026-09-15 (grok 0.2.x): ``/model`` lists the models, and selecting one opens an effort
    list — ``Extra High Effort`` / ``High Effort (active)`` / ``Medium Effort`` / ``Low Effort``,
    each followed by a prose description. The earlier probe captured only stage 1 and recorded
    ``efforts: []`` with a note that grok exposed no effort vocabulary. It does; the first stage
    simply never showed it.

    Rows map through the SHARED :func:`_known_efforts`, so grok gets the same closed vocabulary
    and canonical order as every other CLI, and a description row that maps to nothing is dropped
    as noise rather than becoming an "effort".
    """
    lines = _strip_ansi(str(screen or "")).splitlines()
    bodies = _grok_row_bodies(lines, what="effort picker")
    efforts = _known_efforts(_grok_split_row(body)[0] for body in bodies)
    if not efforts:
        raise ValueError("grok effort picker had no parseable effort rows")
    return efforts


# ---- grok model stage ----
def parse_grok_model_picker(screen: str) -> dict:  # TRAIN-MODULE: grok /model completion parse
    """Parse grok's completion rows into names plus (when shown) descriptions.

    The input hint is a structural anchor: ``/model <model> [effort]``. Live 2026-07-12 proved that
    selecting a displayed name inserts it verbatim and ``/model Grok Build`` changes the status bar
    from Composer 2.5 to Grok Build. The display names therefore ARE switch arguments.

    Live 2026-09-06 (grok 0.2.103) proved the row format changed: rows used to be a fixed-width
    padded ``name<2+ spaces>description`` table for every row. Now only the ``(current)`` row
    carries a description at all (single space before it, no padding), and every other row is a
    bare name with nothing after it — e.g. ``Grok 4.6 (current) SpaceXAI's latest frontier model``
    next to a plain ``Grok 4.5``. Both shapes are handled: a legacy padded gap is still split on if
    one is present, ``(current)`` is the fallback boundary, and a row with neither is name-only.

    1.0.46 adds ``[window]`` between model and effort in the completion hint;
    the surrounding bounded catalog stays the same. Both hints are accepted.
    """
    lines = _strip_ansi(str(screen or "")).splitlines()
    if not any(re.search(r"/model\s+<model>\s+(?:\[window\]\s+)?\[effort\]", ln, re.I) for ln in lines):
        raise ValueError("grok '/model <model> [effort]' completion hint not found")
    bodies = _grok_row_bodies(lines, what="model completion")
    rows = []
    for body in bodies:
        name, description = _grok_split_row(body)
        if name:
            rows.append({"name": name, "description": description})
    names = _dedupe(row["name"] for row in rows)
    if not names:
        raise ValueError("grok model completion had no model rows")
    return {"models": names,
            "descriptions": {row["name"]: row["description"] for row in rows if row["description"]}}


def parse_grok_window_picker(screen: str) -> list:
    """1.0.46 inserts a context-window completion between model and effort."""
    text = _strip_ansi(screen)
    if not re.search(r"/model\s+(?!<model>)[^\n]+", text):
        raise ValueError("grok context window stage has no selected model input")
    bodies = _grok_row_bodies(text.splitlines(), what="context window picker")
    labels = [_grok_split_row(body)[0] for body in bodies]
    if not labels or not all(re.fullmatch(r"\d+[kKmM]", label) for label in labels):
        raise ValueError("grok context window picker had no bounded window choices")
    return labels


# ---- opencode (PANE: /models dialog) -----------------------------------------------------------
def parse_opencode_model_dialog(screen: str) -> dict:  # TRAIN-MODULE: opencode /models dialog parse
    """Parse the full provider-grouped ``Select model`` dialog.

    The ``Recent`` block uses padded model/provider/price columns, then the full catalog is grouped as
    a provider heading followed by its model rows. We store the grouped catalog (Recent is a duplicate
    view), splitting only the optional padded price column so prose model names survive intact.
    """
    lines = _strip_ansi(str(screen or "")).splitlines()
    head = next(((i, ln.index("Select model")) for i, ln in enumerate(lines)
                 if "Select model" in ln), None)
    if head is None:
        raise ValueError("opencode 'Select model' dialog header not found")
    start, col = head
    # Slice at the modal column: the base composer remains visible to its left and must never become
    # a fake row (live examples: ``Ask``, ``Build``).
    modal = [ln[max(col - 2, 0):].rstrip() for ln in lines[start + 1:]]
    end = next((i for i, ln in enumerate(modal)
                if re.search(r"Connect\s+provider\s+ctrl\+a", ln, re.I)), None)
    if end is None:
        raise ValueError("opencode model dialog footer not found (capture may be truncated)")
    modal = modal[:end]

    blocks = []
    block = []
    for ln in modal:
        body = ln.strip().lstrip("●❯›>* ").strip()
        if body:
            block.append(body)
        elif block:
            blocks.append(block)
            block = []
    if block:
        blocks.append(block)

    rows = []
    groups = [group for group in blocks
              if group and group[0].lower() not in {"search", "recent"}]
    provider_names = [group[0] for group in groups]
    for group in groups:
        provider = group[0]
        for raw in group[1:]:
            parts = [p.strip() for p in re.split(r"\s{2,}", raw, maxsplit=1) if p.strip()]
            model = parts[0]
            if model:
                rows.append({"name": model, "provider": provider,
                             "price": parts[1] if len(parts) > 1 else ""})
    # Recent carries a few valid rows not repeated in the grouped portion (live: MiMo V2.5 Free,
    # Big Pickle). Recover its provider column by matching the known provider headings from the same
    # dialog, longest first; no provider guess is allowed.
    recent = next((group[1:] for group in blocks if group and group[0].lower() == "recent"), [])
    recent_rows = []
    for raw in recent:
        no_price = re.sub(r"\s{2,}(?:Free|\$[\d.]+.*)$", "", raw).rstrip()
        provider = next((p for p in sorted(provider_names, key=len, reverse=True)
                         if no_price.endswith(" " + p)), "")
        if provider:
            model = no_price[:-(len(provider) + 1)].strip()
            if model:
                recent_rows.append({"name": model, "provider": provider,
                                    "price": raw[len(no_price):].strip()})
    rows = recent_rows + rows
    models = _dedupe(row["name"] for row in rows)
    if not models:
        raise ValueError("opencode dialog had no provider-grouped model rows")
    providers = {name: _dedupe(r["provider"] for r in rows if r["name"] == name) for name in models}
    return {"models": models, "providers": providers, "rows": rows}


 # ---- qwen (PANE: a SCROLLING /model picker + a real /effort picker) ----------------------------
# LIVE-CAPTURED 2026-07-11 (qwen_model.txt · qwen_model_scrolled.txt · qwen_effort.txt).
#
# THE TRAP THIS PARSER EXISTS TO SURVIVE (tester, 2026-07-11): qwen's ``/model`` picker is a 10-ROW
# WINDOW over a list of 25, and it WRAPS. A first-screen parse would read 10 models, find nothing
# obviously wrong, and store them under a ``calibrated_at`` success stamp — a real-but-INCOMPLETE
# catalog, which is the same quiet lie as a stale one (and a REGRESSION against the settings.json
# read this replaces, which saw all 25). So the parser never returns a bare list: it returns the rows
# KEYED BY THE PICKER'S OWN ROW NUMBER, which turns "did I see everything?" from a guess into
# arithmetic — the probe scrolls, merges, and REFUSES unless the numbers it collected are exactly
# 1..N with no gaps (:func:`_probe_qwen`).
#
# The slug is the row's TRAILING parens — ``[openai] [MiniMax] MiniMax-M3 (MiniMax-M3)`` → the
# ``/model`` arg is ``MiniMax-M3``. The first token is ``[openai]``, the API KIND, never a model.
_QWEN_ROW_RE = re.compile(r"^\s*(\d+)\.\s+(.*?)\s*$")
#: An effort row's label is separated from its description by an EM/EN DASH, not the 2-space gap the
#: other CLIs use (``1. low — Fastest and cheapest``) — so the shared ``_numbered_option`` split
#: would hand the whole sentence to the effort map and every row would fall out as unknown.
_QWEN_DASH_SPLIT_RE = re.compile(r"\s+[—–-]\s+")


def qwen_live_block(screen: str) -> str:  # TRAIN-MODULE: qwen LIVE picker block (never a remnant)
    """The capture, cut down to the LIVE picker box — the LAST one rendered, never an earlier remnant.

    A pty capture is a SCREEN, not an event: a lagging TUI can leave the tail of an earlier render
    sitting ABOVE the current box, and both carry a ``Select Model`` header and a cursor glyph. Reading
    top-down then answers with the OLD cursor — which is the mechanism that makes the whole stale-frame
    class reachable (auditor + tester, 2026-07-11: replaying the OPENING render once, mid-walk, forged
    a closed ring and stamped a partial catalog). The live box is the LAST one; anchoring here means a
    remnant above it can no longer be mistaken for the picker we are actually driving.
    """
    lines = str(screen or "").splitlines()
    heads = [i for i, l in enumerate(lines) if re.search(r"Select\s+Model\b", l, re.I)]
    return "\n".join(lines[heads[-1]:]) if heads else str(screen or "")


def _qwen_box_rows(screen: str, *, header_re: str, footer_re: str) -> list:
    """Rows of an open qwen picker, with the box border ``│`` and the cursor ``›`` stripped."""
    rows = _picker_rows(screen, header_re=header_re, footer_re=footer_re)
    out = []
    for ln in rows:
        body = ln.strip().strip("│").strip()
        body = body.lstrip("›>❯*").strip()
        if body:
            out.append(body)
    return out


def parse_qwen_model_picker(screen: str) -> dict:  # TRAIN-MODULE: qwen /model picker parse (windowed)
    """``{row_number: slug}`` from ONE screen of qwen's scrolling ``Select Model`` picker.

    Keyed by number ON PURPOSE — the picker shows 10 rows of 25, so a single screen is a WINDOW, not
    the catalog. The numbers are the row identities: merging the windows and checking the merged keys
    are exactly ``1..N`` is what proves the probe saw the whole list rather than a plausible prefix.

    Raises ``ValueError`` if the picker header isn't there, or if a screen of it yields no rows.
    """
    rows = _qwen_box_rows(qwen_live_block(screen), header_re=r"Select\s+Model\b",
                          footer_re=r"(Enter to select|Esc to close|─{4,}|-{8,})")
    out: dict = {}
    for body in rows:
        m = _QWEN_ROW_RE.match(body)
        if not m:
            continue
        parens = re.findall(r"\(([^()]+)\)", m.group(2))
        slug = parens[-1].strip() if parens else ""       # the TRAILING parens is the /model arg
        if slug:
            out[int(m.group(1))] = slug
    if not out:
        raise ValueError("qwen 'Select Model' picker had no parseable option rows")
    return out


def qwen_cursor_row(screen: str) -> Optional[int]:  # TRAIN-MODULE: qwen /model cursor row
    """The ROW NUMBER the LIVE picker's cursor (``›``) is resting on, or ``None``.

    Read from :func:`qwen_live_block` — the LAST picker box in the capture — not top-down across the
    whole screen. Top-down returned the FIRST cursor glyph it found, so a capture still holding a
    remnant of an earlier render ABOVE the live box answered with the OLD cursor. That is not a corner
    case: it is the mechanism by which a stale frame replaying the opening render made the walk believe
    the cursor was back on its starting row, forging a closed ring around a partial catalog.

    This is the probe's only witness of where the list ends, which is exactly why it must be read off
    the box we are actually driving — and why one reading of it is never enough (see
    :func:`_qwen_challenge_wrap`).
    """
    for ln in qwen_live_block(screen).splitlines():
        body = ln.strip().strip("│").strip()
        if not body.startswith(("›", ">", "❯")):
            continue
        m = _QWEN_ROW_RE.match(body.lstrip("›>❯*").strip())
        if m:
            return int(m.group(1))
    return None


def parse_qwen_effort_picker(screen: str) -> list:  # TRAIN-MODULE: qwen /effort picker parse
    """Effort slugs from qwen's ``/effort`` picker — ``low medium high xhigh max`` (LIVE 2026-07-11).

    Qwen DOES have an effort axis (the goal allowed for it having none; the live surface settled it),
    and it renders it as its own picker: ``› 1. low — Fastest and cheapest; least reasoning.`` The
    label is split off at the DASH, then mapped through the closed effort vocabulary — so the
    ``No effort configured — using the model/provider default.`` line, which is not a numbered row,
    can never become an effort, and neither can a description.

    Raises ``ValueError`` when the picker isn't on screen or yields no known effort — never guesses.
    """
    rows = _qwen_box_rows(screen, header_re=r"Reasoning\s+Effort",
                          footer_re=r"(Enter to select|Esc to cancel)")
    labels = []
    for body in rows:
        m = _QWEN_ROW_RE.match(body)
        if m:
            labels.append(_QWEN_DASH_SPLIT_RE.split(m.group(2))[0])
    efforts = _known_efforts(labels)
    if not efforts:
        raise ValueError("qwen '/effort' picker had no parseable effort rows")
    return efforts


# ---- antigravity (reuse panes._agy_parse_picker) ----------------------------------------------
def parse_antigravity_picker(rows) -> list:  # TRAIN-MODULE: antigravity /model picker parse (reuse)
    """Model names from :func:`panes._agy_parse_picker`'s ``[(name, is_cursor)]`` output."""
    names = _dedupe(n for n, _c in (rows or []))
    if not names:
        raise ValueError("antigravity 'Switch Model' picker had no parseable rows")
    return names


def parse_antigravity_efforts(screen: str) -> list:  # TRAIN-MODULE: antigravity effort slider parse
    """Effort slugs from the ``←/→ Effort`` slider on antigravity's ``Switch Model`` screen.

    Same one-screen shape as kimi (model rows + an effort switch), so it is read the same way — but
    antigravity draws a horizontal SLIDER like claude's, with only two stops::

        Effort  ◂            ◉──────────────────────○            ▸
                            low                   high
                  Faster responses, lighter reasoning — great for simpler tasks

    The label row is found by the same all-tokens rule the claude slider uses: the row whose tokens
    ALL map into the closed effort vocabulary. That is what keeps the bar itself, and the blurb under
    it, out of the list — the exact three lines that leaked into `models` before the picker boundary
    was fixed. LENIENT like kimi's surface parse: an unknown screen yields ``[]`` (the agent keeps
    "auto only") rather than a fabricated list.
    """
    for line in str(screen or "").splitlines():
        toks = line.split()
        if len(toks) < 2:
            continue
        mapped = [_label_to_effort(t) for t in toks]
        if all(m in _EFFORT_ORDER for m in mapped):
            return _sort_efforts(mapped)
    return []


# ---- hermes (PANE: provider picker -> every provider's model picker) --------------------------
def parse_hermes_provider_picker(screen: str) -> dict:  # TRAIN-MODULE: hermes provider-picker parse
    """Provider rows, counts and cursor from Hermes's first picker level."""
    lines = str(screen or "").splitlines()
    if not any(re.search(r"(Model\s+Picker|Select\s+Provider)", l, re.I) for l in lines):
        raise ValueError("hermes provider picker header not found")

    def _clean(s: str) -> str:
        # drop the box border │, the cursor ❯, the '← current' marker and stray whitespace.
        s = s.strip().strip("│ ").strip()
        s = re.sub(r"[←❯›>]", "", s).strip()
        return s

    current = ""
    providers = []
    for ln in lines:
        m_cur = re.search(r"Current:\s*(.+)", ln)
        if m_cur:
            current = _clean(m_cur.group(1))
        # a provider row: "<Name> (<N> models)". The name itself can carry parens (an endpoint like
        # '(minimax.io)'), so match the LAST '(N models)' and take everything before it as the name.
        m_prov = re.search(r"(.+?)\(\s*(\d+)\s*models?\s*\)", ln)
        if m_prov and "current:" not in ln.lower():
            name = _clean(m_prov.group(1))
            if name:
                providers.append({"name": name, "count": int(m_prov.group(2)),
                                  "cursor": ln.strip().strip("│ ").startswith(("❯", "›", ">"))})
    if not providers:
        raise ValueError("hermes provider picker had no '<name> (N models)' rows")
    return {"current": current, "providers": providers}


def parse_hermes_model_picker(screen: str) -> dict:  # TRAIN-MODULE: hermes model-level parse
    """``{provider, models}`` from one Hermes provider's second-level model picker."""
    text = _strip_ansi(str(screen or ""))
    m_head = re.search(r"Model\s+Picker\s+[—-]\s*(.+?)\s*[─-]*╮?\s*$", text, re.I | re.M)
    m_count = re.search(r"Select\s+a\s+model\s*\(\s*(\d+)\s+available\s*\)", text, re.I)
    if not m_head or not m_count:
        raise ValueError("hermes provider model-picker header/count not found")
    provider = m_head.group(1).strip().rstrip("─ ")
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if re.search(r"Model\s+Picker\s+[—-]", ln, re.I))
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("╰")), len(lines))
    models = []
    for ln in lines[start + 1:end]:
        body = ln.strip().strip("│ ").strip().lstrip("❯›>").strip()
        if not body or body.lower() == "cancel" or body.startswith("←"):
            continue
        if re.search(r"(Model Picker|Select a model)", body, re.I):
            continue
        # Model rows are plain one-column entries inside the box. Reject borders/prose.
        if not any(ch in body for ch in "─╭╮╰╯") and len(body) < 160:
            models.append(body)
    models = _dedupe(models)
    expected = int(m_count.group(1))
    if len(models) != expected:
        raise ValueError(f"hermes {provider!r} picker declared {expected} models but parsed {len(models)}")
    return {"provider": provider, "models": models}


# ---- kimi (Kimi Code /model picker: a model list + a Thinking effort row) ---------------------
_KIMI_BOX_GLYPHS = re.compile(r"[│┃╭╮╰╯─━┄┈├┤┬┴┼▐█▛▜▙▟▌▖▗▘▝]")
_KIMI_MODEL_ROW = re.compile(r"(.+?)\s{2,}Kimi Code\b(.*)$")
_KIMI_MARKERS = re.compile(r"^[\s❯›»▸▶>*✦•\-]+")
_KIMI_EFFORT = re.compile(r"(\[)?\s*\b(Low|High|Max)\b\s*(\])?", re.I)


def parse_kimi_model_surface(screen: str) -> dict:  # TRAIN-MODULE: kimi /model surface parse
    """Kimi Code's ``/model`` surface: a MODEL LIST plus a Thinking (effort) row, on one screen.

    Model rows read ``<name>␠␠Kimi Code [← current]``; the ``[All] Kimi Code`` provider TAB is
    skipped. The Thinking row reads ``Low  [ High ]  Max`` — the bracketed one is current. Returns
    the extracted ``models`` (as displayed) + ``efforts`` (lowercased ``low``/``high``/``max``) and
    which of each is current. LENIENT and never raises: an unexpected screen yields empty lists so
    the orchestrator degrades to 'no switch surface observed' rather than fabricating a catalog.
    """
    text = str(screen or "")
    lines = [_KIMI_BOX_GLYPHS.sub(" ", ln).rstrip() for ln in text.splitlines()]

    # models: the block between "Select a model" and the "Thinking" row
    start = end = None
    for i, ln in enumerate(lines):
        low = ln.lower()
        if start is None and "select a model" in low:
            start = i
        if start is not None and low.lstrip().startswith("thinking"):
            end = i
            break
    models, current_model = [], ""
    if start is not None:
        for ln in lines[start + 1: (end if end is not None else len(lines))]:
            m = _KIMI_MODEL_ROW.search(ln)
            if not m:
                continue
            name = _KIMI_MARKERS.sub("", m.group(1)).strip()
            if not name or name.lower() == "all":            # the provider TAB, not a model
                continue
            if name not in models:
                models.append(name)
            if "current" in m.group(2).lower() or "←" in ln or ln.lstrip()[:1] in "❯›▶":
                current_model = name

    # efforts: the Thinking row's Low / [ High ] / Max options
    efforts, current_effort = [], ""
    if end is not None:
        for ln in lines[end: end + 3]:
            for mo in _KIMI_EFFORT.finditer(ln):
                lvl = mo.group(2).lower()
                if lvl not in efforts:
                    efforts.append(lvl)
                if mo.group(1) or mo.group(3):               # the [ bracketed ] one is current
                    current_effort = lvl
            if efforts:
                break

    has_surface = bool(models or efforts)
    return {
        "models": models,
        "efforts": efforts,
        "current_model": current_model,
        "current_effort": current_effort,
        "surface_seen": has_surface,
        "note": (f"observed {len(models)} model(s), {len(efforts)} effort(s)"
                 if has_surface else "no switch surface observed"),
    }

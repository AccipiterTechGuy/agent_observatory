# Parsing a transcript by COLOUR

The T6 stream-validation series spent a dozen regexes reconstructing, from ANSI-stripped text,
distinctions the terminal had already made explicitly. This is the path that reads them instead.

| module | job |
|---|---|
| `observatory/colour_transcript.py` (`render`, `render_pane`) | RENDER a raw ring through pyte into attribute-carrying cell runs |
| `observatory/colour_transcript.py` | CLASSIFY a rendered capture into message / prose / code / diff / chrome |
| `observatory/holo_terminal.py::capture_attrs` | the capture path that preserves attributes |
| `colour_reparse/` | the live Conversation re-parse that wires all of this into the panel |
| `scripts/classify_pane_colour.py` | run the classifier from a terminal, and diff the parse with/without colour |

## The rules, and why none of them names a colour

The RGB values a CLI paints are one operator's theme. A rule keyed on `373737` breaks under a
light theme, on a 256-colour terminal, and after the next CLI restyle — and it breaks *silently*,
which is worse than the shape rules it replaced. Every rule below is a RELATION, and
`tests/test_colour_transcript.py` renders the same transcript under a 24-bit dark palette and a
256-colour light one and asserts the classification is identical.

* **prose** — the pane's own default foreground on its own default background.
* **message** — a background that differs from the default AND is padded across the row. The padding
  is the discriminator: measured live, claude pads a 71-character user message with 49 further cells
  of background, while its status banner's background stops with its word (that one is `chrome`).
* **code** — several different foregrounds within one row. That is what syntax highlighting *is*.
  A short accent span inside prose (an inline `code` word) does not qualify — the accent must carry
  at least half the row.
* **diff** — content drawn on a tint: more than two foregrounds on the tinted run, or two different
  tints on one row (a diff row often carries a second one marking the changed span).
* **chrome** — one accent colour across a row, or a background that stops with its text.

Three signals only visible ACROSS rows finish the job: a blank row carrying the block background
belongs to the block above and below it; a run of bare line-number rows between two code rows is the
same code block; and a lone syntax-coloured row is not code at all (the spinner and the permissions
footer each carry two accent colours — code comes in blocks, chrome does not).

### The one per-CLI rule

opencode gives its user messages no background at all: it draws every chat row in a `┃` gutter and
marks the user's block by painting *that glyph* in an accent, while every other row's gutter is
painted in one of the pane's own background colours — i.e. to be invisible. `classify(...,
gutter_marker=True)` reads that. It is opt-in because it is per-CLI STRUCTURE: claude puts a coloured
glyph in front of its *assistant* rows too, so applying it there would turn replies into user turns.
Per-CLI structure is fine. Per-theme values are not.

### What colour decides, and what it deliberately does not

Colour decides two things: which rows are a typed **message**, and which are **code/diff**. It does
not get the last word on everything.

* **The anti-over-reach guards run FIRST, then colour.** `choice_menu_flags`, `composer_flags` and
  `gutter_splice_flags` say what a row is *not* — a dialog option, the composer's own prompt, a torn
  splice. Colour is the stronger signal for what a row *is*, but a padded background is not a licence
  to archive a dialog selection as a typed turn, so the guards are consulted before a colour
  `message` becomes a user turn. (Ordering matters: it was wrong once, and re-opened a closed leak
  class. A live `/model` picker — `tests/fixtures/raw/claude_live_choice_dialog.ansi` — turns out to
  carry *no* background at all, so a real dialog cannot trigger it either; the ordering is fixed
  regardless, because depending on that measurement is the kind of assumption this series keeps
  paying for.)
* **"No shape heuristic consulted" is scoped to the rule colour REPLACES.** On a fully-coloured
  claude capture, `code_screen_flags` (the line-number-and-spacing rule) is not called at all. That
  is the acceptance criterion, and it holds for claude. It does **not** mean opencode's whole parser
  goes away: there, colour governs only the gutter zone. The indented assistant zone stays
  shape-driven, and *must* — opencode paints its whole screen, so its real reply and its tool status
  line render identically (`Done. hello.py now prints bye.` and `+ Thought: 110ms` both come back
  `chrome`), and deciding that zone on colour would delete genuine replies. Those rules are
  load-bearing there, not vestigial.

## Using it

```python
pane = holo_terminal.capture_attrs(pane_id)          # None when ptyd is down / pyte is missing
colours = colour_transcript.classify(pane)           # None when the capture carries NO colour
lines = pane.text_lines()
out = claude_transcript.parse(lines, colours=colours)  # colours=None → exactly today's behaviour
```

## Scope: what this card does NOT claim

The card lists torn/fused rows, the todo panel, and choice dialogs under "why this is worth doing" —
as classes colour *plausibly* subsumes, not as Acceptance. This work does not demonstrate a torn row
recovered from attributes, and `audit_chat_leaks.py` still reports `torn_row=7` on the live store
(that is the fallback path — see above). Recovering a fused row from the two halves' differing
attributes is a real follow-on with its own fixture and its own card; it is deliberately out of scope
here, and the shape-based `gutter_splice_flags` remains the handler for it.

## Contract

* **Never on the sweep.** Rendering a ring through pyte is far heavier than the stripped capture the
  archive pass takes every ~8s across every pane. `runtime/` and `api/` do not reference
  `colour_transcript`, and a test in each of `test_colour_render.py` / `test_colour_transcript.py`
  fails if that changes.
* **ptyd is not modified.** It already serves the raw stream; the render happens observatory-side.
* **Additive.** `parse(lines)` with no colours returns byte-for-byte what it returned before — pinned
  by a test, because the capture path is shared by all ten runtimes and is the file class that
  already caused one regression this series.
* **The shape rules stay.** They are the fallback for `NO_COLOR`, pipes, dumb terminals and every
  stripped capture already on disk, and they remain pinned by their own real-capture fixtures. When a
  capture is fully coloured they are not consulted (not even called); when it is partly coloured they
  fill the gaps per row.

## What it bought, measured

On a live opencode probe pane (`tests/fixtures/raw/opencode_live_probe.ansi`), today's rules archive
the pane's `ls` output and its `Click to expand` chrome as things the OPERATOR typed. With the
colours supplied both disappear and the genuine reply survives — the gutter ambiguity that the whole
of `opencode_screen.py` fights is simply not ambiguous once the attributes are read.

## The `audit_chat_leaks.py` acceptance check, and why the number cannot move here

The card's Acceptance asks for `scripts/audit_chat_leaks.py` clean on both CLIs. Run against the live
store it is **not** clean — claude `torn_row=7 / growing_prefix=5 / object_repr=2 / status_leak=1`,
opencode `repeated_turn=6 / growing_prefix=6` (2026-07-20). That is not this work regressing: the
script scans **stored** chats, which were produced by the **archive sweep**, and this card's own
Notes forbid putting colour on the sweep. An opt-in path that nothing on the sweep calls cannot move
a number measured entirely on the sweep's output. So on the store, the audit measures the FALLBACK
path — today's shape rules — and those pre-existing findings are the fallback's, unchanged.

What this work *can* be held to is the other direction, and it is pinned as a test
(`test_reparsing_with_colour_introduces_no_audit_leak_class`): run the audit's own detectors over
real captures re-parsed WITH colour, and colour must not introduce a class the shape rules kept out.
Note the audit's nine classes do not include the two leaks colour actually removes here (tool output
and `Click to expand` archived as typed turns), so its count scores both parses zero on the win —
`test_colour_removes_two_real_leaks_from_a_real_opencode_transcript` is what measures that.

One real bug surfaced while checking this: `audit_chat_leaks.py --dir <other-store>` used to report a
FALSE "CLEAN". `--dir` chose which files to list, but the turns are read back through
`chat_history.store`, which always reads the *configured* store — so a foreign `--dir` scanned N
files and found nothing in any of them. It now refuses and tells you to set
`OBSERVATORY_CHAT_HISTORY_DIR` instead. Pinned by `test_audit_chat_leaks.py`.

## Wiring the classifier into the LIVE Conversation panel (on-demand, never the sweep)

The sibling card made the parser *able* to read colour. This card makes the Conversation panel the
operator actually looks at *use* it. The seam is `colour_reparse` (a sibling package, for the same
reason — the never-on-the-sweep contract forbids the module name `colour_transcript` from
appearing under `api/` or `runtime/`, and `api/pane_live.py` reaches the colour path only through
this sibling):

```python
# api/pane_live.py, the /api/session_log Conversation branch, claude & opencode only:
convo = _live_colour_convo(addr, kind)     # colour_reparse: capture_attrs → classify → parse(colours=)
if not convo:
    convo = _convo_from_history(addr)       # fall back to the stored/shape path, byte-for-byte
```

`_live_colour_convo` renders the LIVE raw ring (`holo_terminal.capture_attrs`, the intended door —
it respects `config.PTYD_BASE` and returns `None` on any ptyd/pyte failure), classifies it, and runs
the CLI's own `parse(..., colours=)`. It returns `None` — and the caller falls back to today's stored
path unchanged — for a kind that is not colour-validated (only `claude`/`opencode` are), a pane with
no live ring (ptyd down, pyte missing, a CLOSED/archived pane), or a capture that carries no colour.
Colour REPLACES the shape result wholesale when present; it never partially merges. It is
request-scoped — one render per view, gated by the endpoint's pane-signature cache — and nothing under
`runtime/` imports it, so it never runs on the ~8s archive sweep. Pinned by
`tests/test_live_colour_conversation.py`.

### The phantom-duplicate claim, resolved

The series' Conversation panel showed *phantom duplicate user turns* (`hi` ×2, `/model` ×2,
`make small worm game py` ×2, out of order) even though the colour classifier gets every one of those
rows right. The card's hypothesis was that the duplicates are DOWNSTREAM of the shape sweep's
misclassification desynchronising the ordinal `_user_overlap` alignment in `chat_history.store`, and
that reading the live view by colour would make them disappear **without touching the deduper**.

Confirmed — and by construction, not by luck. The colour path re-derives the Conversation from the
RAW RING for the live view; it does not read the stored, shape-parsed turns at all. There is no
deduper in that path and no stored phantom to reproduce: the live view is a fresh, correctly-classified
read of the current screen. The endpoint test feeds a distinct `STORED_PHANTOM_SENTINEL` down the
stored path and proves the colour response carries the real turns and never the sentinel — i.e. the
stored phantoms are bypassed entirely. (The stored chat the sweep writes still carries its own
duplicates; whether to also fix the *store's* ordinal alignment is a separate, store-level card — this
read path is explicitly forbidden from touching `store.py`, and does not.)

### One classifier gap a live claude coder pane exposed: the compact tool-result diff

Verifying against a live claude pane (rule 3, "hand off only what you have seen working") caught a
regression the fixtures did not: claude's tool-result COMPACT diff draws just a line number in one
accent and the source in one more — ` 147 +` then the code. That is **two** foregrounds on one tint,
*exactly a padded user bubble's count*, so `classify` read every such row as a `MESSAGE` and the parser
then archived a whole file-write diff as typed **user turns** — worse than the shape path, which
`code_screen_flags` kept out. The `● Update(...)` file-write in the card's own target session
(`make small worm game py`) would have leaked this way.

The fix restores the *intent* of the existing message/diff threshold. Its docstring already justified
"three foregrounds, not two" as "a bubble's only other foreground is the prompt glyph" — true because
the glyph is a **single character**. `block_fgs_big` makes that precise: it counts only foregrounds
that ink MORE than a glyph and are NOT the pane's own default fg. A diff row's line-number + source
pair is then two *substantial non-default* colours (a diff); a bubble's text + 1-char glyph is one (a
message); and a whole-screen-painting CLI's reply drawn in its default fg with one highlighted filename
is one (a reply, not a diff — the opencode indent-zone case, which must stay `chrome`). It is a
RELATION, keyed on no value, and it flips zero rows across the four existing real-capture fixtures.
Recorded live as `tests/fixtures/raw/claude_live_toolresult_diff.grid.json` and pinned by
`test_a_compact_toolresult_diff_row_is_a_diff_not_a_user_message` and the live-path twin.

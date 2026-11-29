# Reference — how Claude Code renders tool calls on screen

Ground truth for `observatory/claude_tool_call_history.py`. Captured live 2026-07-20 from pane
`66a21c3795e8` (Claude Code v2.1.215, sandbox cwd) driven through a deliberate sweep of the tool
surface: Bash, Read, LS, Write, Edit, NotebookEdit, WebSearch, WebFetch, Skill, Cron
create/list/delete, background-task output/stop, Agent, SendMessage, Artifact.

Why this file exists: the extractor was written against a rendering that Claude no longer emits, and
nothing recorded what it emits *now*. Every regex below was checked against the raw PTY ring
(`GET /sessions/<id>/snapshot?render=strip`), not against memory or a hand-written fixture — the
distinction that the stream-validation series exists to enforce.

**Status: the extractor captured 10 of ~19 distinct tool activities on this run, and stored 3 of
them twice.** The shape tables below are the whole explanation.

---

## 1. What the extractor matches today

```python
_TOOL_PAREN_RE   = re.compile(r"^●\s+([A-Z][A-Za-z]+)\((.*)\)\s*$")
_TOOL_SUMMARY_RE = re.compile(r"^●\s+(.+?)\s*\(ctrl\+o to expand\)\s*$", re.IGNORECASE)
_RESULT_RE       = re.compile(r"^\s*⎿\s+(.*)$")
```

Three assumptions are baked in, and each one is violated by real output:

1. a leading `●` **with a space after it**
2. a tool name of `[A-Z][A-Za-z]+` — one word, no space, no digits
3. the closing `)` is the **end of the line**

---

## 2. Shapes observed — the header row

| # | Rendered (verbatim) | Matched? | Why |
|---|---|---|---|
| 1 | `● Write(snake_game_v3.py)` | ✅ | the canonical form |
| 2 | `● Fetch(https://docs.anthropic.com/en/docs/claude-code/overview)` | ✅ | |
| 3 | `● Skill(api)` | ✅ | |
| 4 | `● CronCreate(17 4 15 1 *: This is a test cron job …)` | ✅ | args may be truncated with `…` |
| 5 | `● CronDelete(8b1af9cb)` | ✅ | |
| 6 | `● Agent(Trivial pingbot demo agent)` | ✅ | |
| 7 | `● Artifact(list)` | ✅ | |
| 8 | `● Web Search("Claude Sonnet 5 release notes")` | ❌ | **space inside the tool name** — `[A-Z][A-Za-z]+` stops at `Web` |
| 9 | `● CronList` | ❌ | **no parentheses at all** — a bare, argument-less tool |
| 10 | `● Stop Task` | ❌ | bare **and** spaced |
| 11 | `● Task Output(non-blocking) bn0npsa8v` | ❌ | spaced name **and trailing text after `)`** — `\)\s*$` fails |
| 12 | `● main` | ❌ | a lone word on a `●` row (a git-branch indicator, NOT a tool — see §5) |

So the misses split into three fixable classes: **spaced names** (8, 10, 11), **bare names with no
args** (9, 10), and **trailing text after the closing paren** (11).

---

## 3. Shapes observed — the collapsed activity row

These are what the CLI prints INSTEAD of a header when it folds several calls together. They carry
**no `●` and no `(ctrl+o to expand)` suffix**, so `_TOOL_SUMMARY_RE` never fires:

```
 Read 1 file, listed 1 directory
 Ran 1 shell command
  Read 1 file
Read 1 file, ran 1 shell command
Making 1 scratchpad edit +2…
Making 1 scratchpad edit +28, running 1 shell command…
  Reading 1 file…
● Reading 1 file, running 1 shell command…
● Running 1 shell command…
```

Two tenses, and the distinction is load-bearing:

* **present participle + `…`** (`Reading 1 file…`) — still running
* **past tense, unmarked** (`Ran 1 shell command`) — finished

`claude_transcript.py` already models exactly this (`_WORK_STATUS_RE`, `_TOOL_SUMMARY_RE`,
`_PAST_TOOL_VERBS`) in order to keep these rows OUT of chat — correctly, they are not prose. But
nothing then routes them INTO `tool_calls`. **They are filtered out of one stream and dropped on the
floor rather than handed to the stream that owns them.** That is the single largest cause of the
under-capture: every Bash, Read, LS and Edit on this run was lost this way.

Note some of these rows DO carry a `●` (last two above) and some don't — the glyph is not a reliable
discriminator for this class.

---

## 4. Shapes observed — the result / continuation row

Always `⎿`, indented two spaces. **Two different characters follow it:**

```
  ⎿  $ ls /home/user/agent_observatory/sandbox | head -50     <- ASCII space, then `$ ` for a command
  ⎿  $ python3 -c "import pygame; print(pygame.version.ver)" 2>&1
  ⎿ \xa0Wrote 157 lines to snake_game_v3.py                      <- NBSP (U+00A0)
  ⎿ \xa0Scheduled 8b1af9cb (17 4 15 1 *)
  ⎿ \xa0Cancelled 8b1af9cb
  ⎿ \xa0sleep 120 · stopped
  ⎿ \xa0Received 439 bytes (301 Moved Permanently)
  ⎿ \xa0Did 1 search in 10s
  ⎿ \xa0Successfully loaded skill
  ⎿ \xa0Initializing…
  ⎿ \xa0Fetching…
  ⎿ \xa0(No output)
  ⎿ \xa0Updated cell cell-1:
  ⎿ \xa0User declined to answer questions
  ⎿ \xa0Backgrounded agent (↓ to manage · ctrl+o to expand)
  ⎿ \xa0Allowed by auto mode classifier
  ⎿ \xa0Agent "a5595daf180583aba" was stopped (completed); resumed it in the background …
  ⎿ \xa0◻ Cron lifecycle demo (create/list/delete)                <- todo item, not a tool result
  ⎿ \xa0✔ Cron lifecycle demo (create/list/delete)
```

⚠️ **The NBSP matters.** `_RESULT_RE` uses `\s+`, which in Python DOES match `\xa0`, so it is fine
today — but any hand-written fixture typed with a normal space will not reproduce the real byte, and
any future rule using `[ ]` or `.split(' ')` will silently miss every one of these rows. It is the
same class of trap as the `(ctrl+o to expand)` suffix that is no longer emitted.

`⎿  $ …` (ASCII space + `$`) is the **Bash command echo** — the only place the actual command text
appears. Recovering the missing Bash entries most likely means pairing this row with its collapsed
`Ran 1 shell command` summary.

---

## 5. Rows that look like tools and are NOT

Anti-over-reach set — this repo's recurring failure is a rule that eats real content:

```
● high · /effort                      <- the model/effort status bar
● main                                <- git branch indicator
● Agent "Trivial pingbot demo agent" finished · 1s      <- completion NOTICE, not an invocation
● There's already snake_game.py and snake_game_v2.py …  <- ordinary assistant prose on a ● bullet
```

The last one is the important one: **`●` is the assistant bullet, not a tool marker.** Anything
matching a bare `● <word>` as a tool will swallow prose. Shape 12 (`● main`) and shape 9
(`● CronList`) are textually indistinguishable — both are `● ` plus one capitalised-ish word. A
bare-name rule therefore needs a closed allowlist of tool names, never a general pattern.

---

## 6. Word fusion in the capture

Many rows come off the ring with spaces collapsed:

```
●Running1shellcommand…
●Write(snake_game_v3.py)
●Created sandbox/snake_game_v3.py—agraphicalSnakegameusingpygame(arrowkeys/WASDtomove,…)
```

The same row also appears correctly spaced elsewhere in the ring. So the fused form is a *capture*
artifact (a repaint sampled mid-write), not what the CLI emits — the qwen trio hit this and fixed it
with a dewrap step (`801f58e`). Any claude rule anchored on `●\s+` will intermittently miss the
fused variant, which is a plausible contributor to the duplicate stores in §7: the fused and spaced
forms of one call do not compare equal.

---

## 7. Measured result for this run

| tool activity on screen | in `tool_calls`? |
|---|---|
| Bash × 5+ (`ls`, `pygame` probe, `py_compile`, `pwd`, `curl`, `rm`, `sleep 120`) | ❌ |
| Read / LS (`Read 1 file, listed 1 directory`) | ❌ |
| Write `snake_game_v3.py` | ✅ |
| Edit (`Making 1 scratchpad edit +2`) | ❌ |
| NotebookEdit (`Updated cell cell-1:`) | ❌ |
| Web Search | ❌ |
| Fetch | ✅ |
| Skill(api) | ✅ ×2 (**duplicate**) |
| CronCreate | ✅ ×2 (**duplicate**) |
| CronList | ❌ |
| CronDelete | ✅ |
| Task Output | ❌ |
| Stop Task | ❌ |
| Agent | ✅ ×2 (**duplicate**) |
| SendMessage | ❌ |
| Artifact(list) | ✅ |

**10 stored entries for ~19 distinct activities, 3 of them duplicated.**

Nothing stored is WRONG — every captured entry names a real tool with a real target, and no tool
row leaked into chat_history (verified clean on the same run). The defect is under-capture plus
duplication, not misattribution. But a run record that says the agent wrote one file and never ran
a shell command is not one you can audit a run from.

---

## 8. Fix order suggested by the evidence

1. **Route the collapsed activity rows into `tool_calls`.** Biggest win by count — it is every
   Bash/Read/Edit on this run — and the predicates already exist in `claude_transcript.py`; they
   just need a destination instead of a bin.
2. **Widen the header regex** for spaced names, bare names (allowlist only — see §5), and trailing
   text after `)`. Cheap and self-contained.
3. **Dedupe on (tool, target, nearby-ts)** to kill the ×2 stores, after checking whether §6's word
   fusion is what defeats the current equality.

Re-run `python3 scripts/audit_chat_leaks.py` after any change: chat was CLEAN on this run and must
stay that way — routing more rows into `tool_calls` must not become a new path into chat.

---

## 9. Code screens — "skip until the numbers end"

A tool that writes or reads a file renders its body as **line-numbered rows**. When the block's
`● Update(<path>)` header is on screen, the tool block swallows them. When the capture opens
mid-output the header has scrolled off — a **headerless code screen** — and the rows must be
recognised on their own. The rule is exactly what it sounds like: once numbered rows start,
**skip until the numbers end**.

```
● Update(~/…/operator_settings/store.py)
  ⎿ Added 16 lines
      619      return list(load()["wavefront"]["custom_commands"])
      620                                        <- blank source line: bare number, no code
      622 +def effective_wavefront_release_from_jail() -> bool:
      623 +    """Whether the NEXT wavefront spawn should release exec…
     ...                                         <- elision marker for a skipped region
      636  def effective_wavefront() -> dict[str, Any]:
```

**A block ends only when the numbering does.** Three row kinds belong to it, and missing any one
leaves that row in chat:

| row | shape | note |
|---|---|---|
| code | `      622 +def effective_…` | may carry a `+`/`-` diff mark |
| context | `      636  def effective_…` | no mark — a READ excerpt has none at all |
| continuation | `      748` · `     ...` | blank source line / elision — **no code of its own** |

### The three gaps that let rows through (live 2026-07-20, crew pane 10e53c550227)

1. **The gap after the line number is the source file's own indentation** — not something the CLI
   bounds. `749          # gallery_settings…` has TEN spaces; the rule allowed six, so it matched
   nothing in a deeply-indented file.
2. **A read excerpt is context-only.** Requiring a `+`/`-` mark somewhere in the run left the whole
   block unproven. A second proof is needed: every row having a WIDE gap (3+ spaces) after the
   number. That is what separates a source row from numbered PROSE — `42 files matched` and
   `3 of the tests fail` carry exactly one space.
3. **A block can OPEN on a continuation row.** `      748` is a blank source line, so it cannot
   start a run; the block therefore began at 749 and left 748 behind — archived as a user turn.
   The block must extend BACKWARD over continuation rows as well as forward.

### Guards that must stay

* a run needs **2+ rows** — a lone number is never a code block
* it needs **one of two proofs**: a diff mark, or every row wide-gapped
* `1. first item` never matches at all (no whitespace after the digit), so markdown lists are safe

Three code rows from one live screen were archived as words the operator typed before this was
fixed. Pinned by `tests/fixtures/screens/claude_headerless_code_wide_indent.txt` — a real capture,
with a second test asserting the fixture still contains the rows it guards.

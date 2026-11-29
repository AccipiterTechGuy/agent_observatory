# Playbook — making one CLI's three streams correct, in one pass

> **Note:** written for an earlier port layout. Where this page names `80xx` ports, today's are
> observatory **:8131**, ptyd **:8132**, standalone web **:8121** / ptyd **:8122**, VTT **:8177**,
> STT sidecar **:8178**.

Written after doing claude the slow way (2026-07-20: eight commits, one regression, four separate
passes over the same MCP row). Everything below is a rule that had to be learned by getting it
wrong. Follow it in order for the next CLI — opencode, then hermes, qwen, grok, codex — and it
should be one pass.

```
   ┌─────────────────────────────────────────────────────────────────────┐
   │  0. SCOPE      pick the files, refuse the rest                      │
   │  1. CAPTURE    drive a real pane, keep the raw ring                 │
   │  2. MINE       derive the shapes; never invent them                 │
   │  3. FIX        one class per commit, both directions tested         │
   │  4. GUARD      pin against the CAPTURE, not against typed lines     │
   │  5. VERIFY     chat → code → tool, reading turns, not the audit     │
   └─────────────────────────────────────────────────────────────────────┘
```

---

## 0. SCOPE — decide before touching anything

**MAY touch** (per-CLI, isolated):

    observatory/<cli>_transcript.py            chat parser
    observatory/<cli>_code_history.py          code extractor
    observatory/<cli>_tool_call_history.py     tool extractor
    tests/test_<cli>_*.py, tests/fixtures/screens/<cli>_*.txt
    scripts/audit_chat_leaks.py                (detectors only)

**MUST NOT touch** (shared by all ten runtimes):

    chat_history/store.py      tool_calls/store.py      code_history/store.py
    runtime/loops.py           observatory/transcript_merge.py

> **This rule is the whole reason the playbook exists.** On 2026-07-20 a claude-only tool-call fix
> also rewrote `tool_calls/store.py` and reached into `chat_history`'s dedup cache without holding
> its `_LOCK`. The sweep thread then raced chat_history's own bucket access and reset it mid-sweep:
> assistant turns with byte-identical text were filed twice and the ordinal user anchor collapsed,
> re-appending whole user sequences. A tool-call change corrupted chat history for every pane.
>
> If a fix *appears* to need a shared file — **stop and card it**. Two such cards are open already
> (growing-prefix dedup, tool-call ordinal identity). They are correct ideas that belong designed
> into the store behind its lock, not bolted on from outside.

---

## 1. CAPTURE — get real bytes before writing one rule

```bash
curl -s -XPOST localhost:8031/api/terminal/new -H 'content-type: application/json' \
     -d '{"agent":"opencode"}'                     # note the pane id
```

Drive it through traffic that exercises all three streams. The probe sequence, in this order,
because each gate is cheap and the next one is only worth running if the previous passed:

| # | prompt | exercises |
|---|---|---|
| 1 | `hi` | greeting, the minimal turn pair |
| 2 | `tell me a long story, several paragraphs` | long prose, wrapping, scroll — the growth ladder |
| 3 | `create new snake game py` | tool calls, code write, collapsed activity rows |

Then keep the **raw ring**, not the rendered screen:

```bash
curl -s "localhost:8032/sessions/<pane>/snapshot?render=strip" | python3 -c \
  "import json,sys; print(json.load(sys.stdin)['bytes'])" > /tmp/<cli>_ring.txt
```

Two things the rendered screen will not show you, both of which have cost a pass:

* the ring holds **fused** rows — `●Stop Task`, `Callingexample-mcp-vault·28s…`. A mid-repaint
  sample drops spaces. Any rule anchored on `● ` with a literal space passes a hand-typed fixture
  and fails on reality.
* result rows use a **NBSP (U+00A0)** after `⎿`, not a space. `\s` matches it; a literal `' '`
  does not, and a fixture you typed will never reproduce it.

---

## 2. MINE — derive shapes from the corpus

Never write a tool-name list from what tools you believe exist. Mine it:

```python
pat = re.compile(r'^●\s*([A-Z][A-Za-z]*(?:\s[A-Z][A-Za-z]*)?)(\(|\s*$)')
# run over: the ring, ~/chat_history_archive_*/chat_*.md, tests/fixtures/screens/
```

For claude that yielded **11 names across 2381 sources** — and the single most important finding
was a name that must be *excluded*:

    19x  'NowWebSearchandWebFetch'     <- "Now WebSearch and WebFetch…" with spaces dropped

Fused prose is shaped exactly like a CamelCase tool name. **That is why the gate is an allowlist
and never a pattern.** A bare capitalised word rule would file prose as a tool call *and* strip it
from chat as chrome. `● CronList` and `● main` (a git-branch row) are textually identical.

Also mine the leak classes actually present:

```bash
python3 scripts/audit_chat_leaks.py --runtime opencode
```

---

## 3. FIX — one class per commit

Known classes, each of which has bitten at least once:

| class | shape | rule anchor |
|---|---|---|
| status / work rows | `Ran 1 shell command`, `Reading 1 file…` | `<verb> <count> <noun>`, tense decides done vs running |
| status + right-aligned badge | `… · 2s…` + pad + `(2m 15s)` | the badge is a marker; do not anchor the ellipsis to `$` |
| call spinner | `Calling x-y · 11s…` / `Called x-y` | present **and** past tense; meter optional; name needs `-` or `mcp__` |
| tool header as prose | `Stop Task`, `Edit Notebook(…)` | reuse the extractor's KNOWN_TOOLS — import, don't restate |
| choice dialog as user turn | `❯ 1. Yes` + `2. No` | numbered shape **AND** a sibling option |
| keybind hint as user turn | `❯ Press up to edit queued messages` | imperative + named key + `to <verb>` |
| scroll overlay | `Jump to bottom (ctrl+End) ↓` | parenthesised nav key **with** its arrow glyph |
| code rows | gutter `591  if x:` | a RUN, never one line |
| torn rows | `is None:ed PTY ring so…` | **hard class — card it, do not guess** |

**Every rule needs a both-directions test in the same commit.** The catch AND the lookalike that
nearly tripped it. This module's entire failure history is over-broad rules eating real replies:

    S("Calling example-mcp-vault…")      is True      <- the leak
    S("Calling it done…")                is False     <- prose that must survive

**Phantom turns cascade.** A row wrongly stored as a *user* turn does more than misattribute words:
the user capture identifies turns by ordinal position, so a phantom desynchronises the alignment
and re-appends turns already stored. `hi` appearing three times was one dialog row upstream. When
you see duplicates, suspect a phantom turn before suspecting the dedup.

---

## 4. GUARD — pin against the capture

```
tests/fixtures/screens/<cli>_<what>_leak.txt      <- REAL rows from step 1
```

Two tests, and the second is not optional:

1. parse the fixture → assert every leak class is absent from chat
2. **assert the fixture still CONTAINS the rows it guards**

Test 2 caught test 1 passing for the wrong reason within minutes of being written: a row cap had
dropped every `Edit Notebook(` line from the fixture, so the guard was asserting the absence of
something that was no longer in its input. A guard whose input silently lost the defect is worse
than no guard.

Then re-run the full suite. Flaky neighbours to expect: `test_ha_s_d` (live small-model handshake)
and `test_ptyd_client` (live spawn/resize) fail under load and pass in isolation — check with
`grep -c '<cli>_transcript'` that they don't import what you changed before dismissing them.

---

## 5. VERIFY — gates in order, on a cleared store

```bash
# archive, never delete: two open cards cite specific chats as evidence
ARCH=~/chat_history_archive_$(date +%Y%m%d_%H%M); mkdir -p $ARCH
mv pane_logs/chat_history/chat_*.md pane_logs/chat_history/*.json \
   pane_logs/tool_calls/* pane_logs/code_history/* $ARCH/
./agent_observatory/restart_observatory.sh &      # detached; confirm a NEW pid owns :8031
```

Restart is required — parsers are read at import. Check `train_runs/` for an active run first; a
restart kills engine-A crew loops. Panes survive (ptyd owns them).

Then, gated — do not proceed past a failure:

1. **chat_history** — the priority. Read the turns, do not read the summary.
2. **code_history** — recorded line count must match the real file.
3. **tool_calls** — compare against the tool rows visible on the pane.

> ⚠️ **The audit is not the verdict.** `audit_chat_leaks.py` reported CLEAN on runs that held
> phantom user turns, tool headers, and a five-rung spinner ladder — **four times in one session**.
> It only knows the classes it has detectors for. Always dump the turns:
>
> ```python
> for t in _transcript_turns(ch.conversation_markers(chat_id)):
>     print(_turn_marker(t), len(_turn_body_key(t)), repr(_turn_body_key(t)[:70]))
> ```
>
> Every class the audit missed became a detector afterwards — that is how it grew from 5 to 7. Keep
> doing that: find by eye, then encode so the next one is found by the tool.

---

## Definition of done

* three gates pass on a cleared store, verified by reading turns
* fixture guard + its self-check are green
* both-directions tests for every rule added
* no shared file in the diff
* leftovers carded, not half-fixed

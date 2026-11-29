# Reference — how opencode renders tool calls on screen

Ground truth for `observatory/opencode_tool_call_history.py` and `observatory/opencode_screen.py`.
Sibling of `claude_tool_call_rendering.md`; same method, same purpose — record what the CLI
actually emits, so rules are written from bytes rather than from memory.

Captured live 2026-07-20 from panes `7e26816dc8da` and `a064aa754622` (OpenCode 1.18.3,
MiniMax-M3), plus a mining pass over **120 opencode sources** (chat archives + this repo's
fixtures).

---

## 1. The layout — and why opencode leaks differently from claude

opencode splits the screen into two zones, and the whole problem lives in the first one:

```
  ┃  <text>          the GUTTER  (U+2503)   — user messages AND tool output
     <text>          the INDENT  (4+ spaces) — assistant prose
```

Claude marks roles with distinct glyphs (`❯` user, `●` assistant). **opencode does not.** The
gutter is a single lane carrying two different things:

| in the gutter | what it is |
|---|---|
| `┃  do safe tool calls` | a message the operator typed |
| `┃  === GLOB py files (count) ===` | **bash output** |
| `┃  7` | bash output |
| `┃  USER=user HOME=/home/user SHELL=/bin/bash` | bash output |
| `┃  SYNTAX_OK` | bash output |
| `┃  total 140 drwxrwxr-x 21 user user …` | `ls` output |
| `┃  # Todos` | the todo panel |
| `┃  [✓] Create small Python game in sandbox` | todo panel row |

Everything in that table except the first row was archived **as words the operator typed**. That is
the defining opencode defect: it fabricates user turns, which misattributes words to the person and
then cascades — a phantom turn desynchronises the ordinal user-capture alignment, so REAL prompts
get re-appended (one live chat holds `# Todos` four times and one real prompt twice).

---

## 2. Tool-call shapes — measured frequency

Mined across 120 opencode sources:

| # | shape | count | matched today? |
|---|---|---:|---|
| 1 | `┃  [✓] Create small Python game in sandbox` | 207 | ✅ dropped (`_is_todo_panel`, 7d9a2ce) |
| 2 | `┃  # Todos` | 92 | ✅ dropped (same) |
| 3 | `┃  === GLOB py files (count) ===` | 43 | ❌ **leaks as a user turn** |
| 4 | `   + Thought: 307ms` | 10 | ✅ `_CHROME_THOUGHT_RE` |
| 5 | `→ Asked 3 questions` | 8 | ❌ **leaks as assistant prose** |
| 6 | `▣  Build · MiniMax-M3 · 2.6s` | 5 | ✅ `_CHROME_BUILD_PREFIX_RE` |
| 7 | `┃  $ python3 -m py_compile x.py` | 4 | ✅ `_BASH_HEADER_RE` → tool=Bash |
| 8 | `┃  # Wrote hello.py` | 1 | ✅ `_HEADER_RE` → tool=Write |
| 9 | `┃  ← Edit hello.py` | 1 | ✅ `_EDIT_HEADER_RE` → tool=Edit |

The extractor's three header rules (7, 8, 9) are correct and match real output. The gap is not the
headers — it is everything **between** them.

---

## 3. What the tool extractor matches

```python
_GUTTER_RE       = r"^\s*┃\s*"                                   # strip first
_HEADER_RE       = r"^#\s+(Wrote|Created|Edit|Read|Updated|MultiEdit|NotebookEdit|Write)\s+(.+?)\s*$"
_EDIT_HEADER_RE  = r"^←\s+Edit\s+(.+?)\s*$"
_BASH_HEADER_RE  = r"^\$\s+(.+)$"
_CODE_LINE_RE    = r"^\d+(?:\s|$)"                               # echoed file body
```

`$ <cmd>` is the ONLY place the actual command text appears — the same role `⎿  $ …` plays for
claude. Everything after it until the next header is command OUTPUT, and that output is what ends
up in chat.

---

## 4. The assistant zone — and one thing that is NOT chrome

Assistant prose is the 4-space INDENT zone. It legitimately contains markdown tables:

```
     Safe tool calls done — all read-only, all inside sandbox/:
     ┌───────────────────────────┬───────────────────────────────────────────┐
     │Call                       │Result                                     │
     ├───────────────────────────┼───────────────────────────────────────────┤
     │pwd                        │/home/user/agent_observatory/sandbox    │
     └───────────────────────────┴───────────────────────────────────────────┘
```

⚠️ **Box-drawing rows here are real content, not chrome.** The model drew that table as its answer.
A rule that dropped `│…│` / `└──┘` would corrupt every table opencode writes. Named explicitly
because it looks exactly like the chrome the parser is otherwise hunting.

---

## 5. Two-column fusion (pane-width artifact)

At certain widths the right-hand sidebar is captured INTO the same row as gutter content:

```
'  ┃  === ENV CHECK (no secrets) ===                          18,571 tok'
'  ┃  USER=user HOME=/home/user SHELL=/bin/bash               2% used'
'  ┃  CELL = 20                                               Safe probe'
'     + Thought: 37ms                                         LSP'
```

The trailing fragment (`18,571 tok`, `2% used`, `LSP`) belongs to a different screen region
entirely. This is the torn/interleaved class — **do not guess a rule for it**; it needs the harness
and real captures at multiple widths, exactly as with claude's mid-repaint tears.

---

## 6. Fix order suggested by the evidence

1. **Bash OUTPUT in the gutter → out of chat.** By far the biggest remaining class (43 `===`
   markers, plus `SYNTAX_OK`, `7`, `USER=user …`, `total 140 …`). The `$ <cmd>` header already
   marks where a command starts; output runs until the next header or a blank gutter row, so the
   block boundary is available — the parser has a `drop_block` mechanism for exactly this and it is
   not covering these rows.
2. **`→ Asked N questions`** (8) — a tool result stored as assistant prose. One narrow rule.
3. **Two-column fusion** — card it, do not guess.
4. **growing_prefix** — carded already; measured worse on opencode than claude (one reply stored at
   1772 / 5561 / 7811 / 11623 / 16650 / 19044 chars in a single run). Needs cross-sweep store state.

After any change: `python3 scripts/audit_chat_leaks.py --runtime opencode`, then **read the turns**
— the audit reported CLEAN on runs holding real leaks four times in one session, because it only
knows the classes it has detectors for.

# Antigravity (Gemini CLI) — Tool-Call & Chrome Shapes (Screen Reference)

Grounded in live captures of pane `85ea8305cfae` (2026-07-23, Gemini 3.1 Pro, agy CLI)
and operator screenshots of the same pane. Same capture caveats as kimi apply: ptyd's
`strip` joins CR-overwritten row redraws into mega-lines, and TUI chrome glues itself to
content rows mid-repaint (`esc to cancelGemini 3.1 Pro · high● ListPermissions(…)`).

Disposition legend: CHAT = belongs in chat_history · TOOL = tool_calls store ·
CODE = code_history store · CHROME = drop everywhere.

## 0. Ring anatomy (why naive line parsing fails)

- A tool row is repainted `○` (running) → `●` (settled) IN PLACE; the strip carries both
  renders, sometimes dozens of rows apart (the settled `● Create(…)` row re-appeared 6+
  times across one capture). Same-signature repeats are repaint residue, not new calls.
- The status bar (`esc to cancel`, `Gemini 3.1 Pro · high`, `? for shortcuts`) is glued
  to WHATEVER row it repainted — prose, tool rows, even a single letter mid-stream
  (`esc to cancelGemini 3.1 Pro · highw`).
- ANSI remnants survive the strip: `[>4;2m[=1;1u`.

## 1. Conversation (CHAT)

- User turn (SUBMITTED, in the scroll region): `> we need to safely test all we can …`
  — the SAME `> ` prefix is used by the LIVE INPUT BOX at the bottom (between two `────`
  border rows, above `Press up to edit queued messages`). Only rows above the input
  region are submitted turns — the input echo must never become a turn (observed bug:
  5 growing copies of one prompt stored as 5 user turns while typing).
- Assistant reply: plain prose rows (bullets/numbered lists kept verbatim).
- Thinking: `▸ Thought for 4s, 798 tokens` header + one short subtitle line
  (`Prioritizing Tool Usage`), or the `▸ Thought Process` variant. Treated like kimi's
  thinking line: the subtitle/spinner rows are CHROME; whether the `▸ Thought …` header
  itself stays as a compact chat line is a plan decision (kimi keeps its thinking line).
- Ask-question (settled): agent question on a `? ` row, operator answer on a `> ` row:
  ```
  ? I have successfully tested almost all background tools. Did the previous tests meet your expectations?
  > Yes, all good!
  ```
  Both stay as CHAT (the `> ` answer is indistinguishable from a typed user turn — it IS one).
  The OPEN question state (asking detection like claude's) is a stretch item.

## 2. Tool calls (TOOL — drop from chat, store in tool_calls)

Settled:      `● ListDir(/home/user/agent_observatory/sandbox)`
Running:      `○ ListDir(/home/user/agent_observatory/sandbox) (ctrl+o to expand)`
Collapse hint: `(ctrl+o to expand)` — never part of the args; strip it.

Observed tools: ListDir, ListPermissions, Bash, WebSearch, Create, Read, Edit, Search,
GenerateImage, ReadURL, Schedule, Agent, ManageTask, ManageSubagents, SendMessage,
DefineSubagent (+ a `Requested Permission:` pseudo-row, §5).

Two argument flavours — the extractor CANNOT tell them apart, both go in `target`:
- ARGS:      `● Bash(echo "Safe command execution test!")`, `● WebSearch(fastest animal)`
- RESULT-IN-PARENS (settled summary replaces the args):
  `● ListPermissions(You have read and write access to the following workspace(s):)`
  `● ManageSubagents(Successfully killed 1 subagent(s) and their descendants.)`
  `● SendMessage(Message sent to "00000000-0000-4000-8000-000000000002".)`
  `● DefineSubagent(Subagent "hello agent" defined successfully. It can now be invoked via invoke_subage...)`
  — the last shows args TRUNCATED with `...` inside the parens.

Special forms:
- Double parens: `● Agent(research: Test Subagent)(This is a test. Reply with 'Subagent
  test successful' and then finish your task.)` — tool=Agent, target=first paren group,
  the second group is the prompt (keep appended or split — plan decision).
- `● Schedule(10s: This is a scheduled timer notification.) (ctrl+o to expand)`
- `● Bash(sleep 120)` — a long-running/background command shows no inline result.

## 3. Shell calls (TOOL)

`● Bash(<cmdline>)` / running `○ Bash(<cmdline>) (ctrl+o to expand)`. Output is NOT
printed inline — it lives behind ctrl+o. Status stays empty unless the args render as a
result (rare for Bash). Do NOT invent exit codes.

## 4. File-write bodies (CODE — drop from chat, store in code_history)

`● Create(/abs/path/file.py)` → Write · `● Edit(/abs/path/file.py)` → Edit
(also accept Write/Replace/MultiEdit verbs defensively).
The body is COLLAPSED behind `(ctrl+o to expand)` — no inline numbered gutter like kimi's.
`diff` is therefore honestly empty unless an inline diff row (`  12 + x`) is ever printed
(the current extractor already watches for that form). An EXPANDED capture (operator
pressing ctrl+o) is the only way to learn whether bodies become scrapable — open item.

## 5. Permission & sub-agent rows (TOOL)

- `● Requested Permission: read file(/home/user/agent_observatory/sandbox/.env)`
  — not a `Tool(args)` row; parse as tool=Permission, target=`read file(/path)`.
- `● ManageTask(list)` / `● ManageTask(kill 90abfba9-…/task-47) (ctrl+o to expand)`
- `● ManageSubagents(You have 1 active subagent(s):)`

## 6. TUI chrome (CHROME — drop everywhere)

- Status bar trio: `esc to cancel` · `Gemini 3.1 Pro · high` · `? for shortcuts`
  (glued to content rows — segment/peel like kimi's `_KIMI_GLUED_TIP_RE`, never drop
  the whole row blindly).
- Spinners: `⣟  Generating...` `⣟  Running...` `⣿  Prioritizing Tool Usage...`
  (braille-only or braille-prefix rows; trailing dots vary `...`/`.`/none).
- Tips: `└ Tip: Use /settings to configure your environment.` / `Tip: Use /skills …`.
- Input region: `────` border rows, the live `> ` echo row, `Press up to edit queued messages`.
- Welcome/logo blocks (`▄▀` art), account/quota rows, `~/path` cwd rows, scrollbar
  gutters (`█░▒▓` tail), `Sources:` blocks and other `▸ ` meta rows (except §1 Thought).

## 7. Color (already wired)

`.tx-term-turn.source-antigravity` — `#548DEA` (static/app.css:1904), matching the
`+ Antigravity` button. User turns keep the global amber `#ffae57`. No CSS work needed —
verification only.

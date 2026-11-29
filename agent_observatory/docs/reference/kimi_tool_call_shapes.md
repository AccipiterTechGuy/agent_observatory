# Kimi Code 0.28.1 — Tool-Call & Chrome Shapes (Screen Reference)

Captured live 2026-07-22 from pane `a0049f388ef1` (kimi `--yolo`, K3, cwd
`agent_observatory/sandbox`) — a session that ran `hi` → `tell a lontg story` →
`make a small worm game` → a full tool self-test. Sources: the ANSI-stripped PTY ring
(ptyd `render=strip`) and operator screenshots of the settled screen.

This catalog is the contract for `observatory/kimi_transcript.py` (chat),
`observatory/kimi_tool_call_history.py` (tool store) and
`observatory/kimi_code_history.py` (code store): every shape below is either
**CHAT** (kept in the conversation), **TOOL** (extracted to `tool_calls/<chat>.jsonl`,
dropped from chat), **CODE** (extracted to `code_history/<chat>.md`, dropped from
chat) or **CHROME** (dropped everywhere).

## 0. Ring anatomy (why naive line parsing fails)

- The PTY is spawned wide; ptyd's `strip` render ANSI-strips the byte stream, so
  CR-overwritten row redraws CONCATENATE into mega-lines (observed >2000 chars)
  holding many segments: `…context: 10% (23.7k/256k)  🌔 · Tip: …  ● Used TodoList…`.
- Kimi REPRINTS the whole conversation (welcome box included) on every repaint;
  the ring holds N near-identical copies. `trim_to_last_repaint` keeps the last.
- Segment starts inside a mega-line are marked by glyphs: `✦ ✨ ● • ⏺ ✗ ✓`,
  moon `🌑–🌘`, braille `⠀–⣿`, box `╭ │ ╰`, the `yolo …` status bar, `context: N%`.
  A segmentation pre-pass (break before each marker) makes line-based rules work.

## 1. Conversation (CHAT)

```
 ✨ hi                                            user prompt (✦ or ✨ marker)
 ● Simple greeting.                              thinking line  -> assistant prose
 ● Hi! What can I help you with today?           reply bullet   -> assistant prose
   The Lighthouse at the End of the Map          prose continuation (3-space indent)
   • Move with arrow keys or WASD, Q to quit     nested bullet INSIDE a reply — still chat
   ```                                           fenced code inside a reply — still chat
 ● Collected your answers                        AskUserQuestion result — SHOWN AS CHAT
   Q AskUserQuestion tool self-test: is this prompt displaying correctly for you?
   - Yes, works fine
```

Rule: `●`/nested `•` bullets and their indented continuations are assistant prose,
EXCEPT the tool shapes in §2 (verb `Used`/`Using`, `Ran/Running a command`,
background-task and agent-run lines).

## 2. Tool calls (TOOL — drop from chat, store in tool_calls)

```
 ● Used Write (worm_game.py) · 73 lines          tool=Write   target=worm_game.py  status="73 lines"
 ● Used Edit (tool_test_tmp.txt) · +1 -1         tool=Edit    status="+1 -1"
 ● Used Read (x.py) · 206 lines                  tool=Read
 ● Used Grep (worm) · 2 matches                  tool=Grep
 ● Used Glob (*.py) · 102 files                  tool=Glob
 ● Used WebSearch (today's date) · 19 results    tool=WebSearch
 ● Used FetchURL (https://example.com) · 261 B   tool=FetchURL
 ● Used ReadMediaFile (tool_test_tmp.png) · image (image/png, 75 B)
 ● Used CronCreate (17 3 1 1 *)                  tool=CronCreate
 ● Used CronDelete (adb4c304)                    tool=CronDelete
 ● Used TaskOutput (bash-lldx628b)               tool=TaskOutput
 ● Used TaskStop (bash-lldx628b)                 tool=TaskStop
 ● Used TaskList                                 BARE form, no parens — whitelist only
 ● Used TodoList                                 BARE form, no parens — whitelist only
 ● Using Write (worm_game.py)                    in-progress form -> folds into the Used row
 ● Using TodoList (Test read-only tools)         args-carrying RUNNING frame of a bare-whitelist
                                                 tool — settles to the BARE row; DROPPED by the
                                                 extractor (never folds, one phantom row per call)
```

Anti-overreach (standing rule): a `●` line is a tool call ONLY with the `Used`/`Using`
verb. Bare-name matching is allowed ONLY for a whitelist of tools kimi renders without
parens (observed: `TaskList`, `TodoList`) — `● Read` alone could be prose.

Tool RESULT bodies (indented lines under the header — drop from chat, may enrich status):

```
 ● Used TaskOutput (bash-lldx628b)
   retrieval_status: not ready                  result lines, 3-space indent
   ... (14 more lines, ctrl+o to expand)        elision line — always tool/chrome
 ● Used TaskList
   cron_jobs: 0
   No cron jobs scheduled.
```

## 3. Shell calls (TOOL)

```
 ● Ran a command                                header (settled)   -> tool=Bash
 ● Running a command                            header (in-progress)
   $ python3 -m py_compile worm_game.py && echo OK    target = the $ line
   OK                                           command output — drop from chat
   Command executed successfully.               settled result -> status
```

Background lifecycle (TOOL, tool=Bash):

```
 ● bash task started in background (Tool self-test: long sleep to be stopped)
 ✗ bash task stopped (Tool self-test: long sleep to be stopped · stopped — Tool self-test complete)
```

## 4. File-write bodies (CODE — drop from chat, store in code_history)

0.28.1 does NOT draw the old `╭─ +N path ─` diff box. A Write/Edit renders as a
numbered gutter under the `Used Write` header:

```
 ● Used Write (worm_game.py) · 73 lines
      1  #!/usr/bin/env python3                  gutter: 5-space indent, number, 2 spaces, code
      2  """Small terminal worm game. …"""
   ... (64 more lines, 74 total, ctrl+o to expand)
 ● Used Edit (tool_test_tmp.txt) · +1 -1
   +1 -1 tool_test_tmp.txt
    +1  line two: EDITED
    -1  line two: PLACEHOLDER
```

## 5. Sub-agent runs (TOOL — drop from chat)

```
 ⏺ Explore Agent Running (Agent tool self-test) · 3 tools · 41s · 10.8k tok   settled
 ⠋ Explore Agent Running (Agent tool self-test) · 0 tools · 0s                 in-progress (braille)
   │ Used Bash (git status --porcelain …) ✓      nested tool detail
   │ - Last modified: 2026-07-22 07:49:33 +0300 … nested output detail
```

AgentSwarm renders the same shape per item. tool=Agent/AgentSwarm, target=the
parenthesised description, status=`N tools · Ns · N.Nk tok`.

The single-Agent LIVE PANEL (CHROME — never the reply): its `● Subagent tools` title
(dropped only with panel evidence in the capture — it wears the reply bullet), the
`Press Ctrl+B to run in background` hint, and the bare `· N tools` counter. Swarm item
rows open with a leading-zero 3-digit index (`001 [⣿…] ✓ …`, `001 Queued...`, `001 x.md`).

Background-question blocks (TOOL, region body drops):
```
 ● Started background question
   task_id: question-0kr4xt76
   description: This is a tool probe …
 ● question task started/completed in background (<description>)
```

The goal-check status block (TOOL, region body drops):
```
 ● Checked goal · no goal
   No current goal.          (dropped only with a Checked-goal row in the capture)
```

## 6. Todo panel (CHROME — NOT the TodoList tool)

The live todo overlay repaints constantly and must vanish from chat:

```
   Todo
   ✓ Test cron create/delete
   ○ Test web/media/agent tools                     pending row (0.28.1)
   ● Test file tools                                current item — SAME bullet as a reply! It is
                                                    the todo-WRITE's rendered body, never prose;
                                                    dropped by content (known ○/✓/Using-args items)
   … +2 more (2 done) · ctrl+t to expand
```

## 7. TUI chrome (CHROME — drop everywhere)

```
 yolo  K3 thinking: high  ~/agent_observatory/sandbox  master [± ↑2]   status bar (also "yolo swarm …";
 yolo  K2.7 Coding thinking  ~/…  master [+365]             the colon-less rebrand variant;
 auto [swarm] K2.7 Coding thinking  ~/…                     the auto-mode form;
 <label> auto  [goal ● active · Ns · N turns]  K2.7 …       the goal-mode form — all die; torn
                                                           heads/heads-ends and the activity-label
                                                           prefix peel off (label = current todo item)
 ● Started goal (<title>) · active / Goal active: / 0 turns · 0 tokens · 0s   goal status rows
                                       /help: show commands               right-side hint (varies:
                                       /init: generate AGENTS.md           /web: use the Web UI…,
                                       /compact compresses context…        /goal for multi-step work…)
 context: 14% (35.1k/256k)              context meter (may share a row)
 🌑 · Tip: @: mention files             idle spinner tip (moon glyph + "· Tip:")
 ⠹ working... · Tip: /init: generate AGENTS.md    busy spinner (braille + "working...")
 ⠋ Composing… · N tokens                busy spinner variant
 Preparing changes... 88 B · 0s elapsed  Write/Edit byte-counter progress — repaints
 Preparing changes for x.py... 99 B · 2s  the 0.28.1 for-path variant; may glue the row it
 Applying changes… 2.5 KB · 4s           repaints over as a tail (peeled). Hundreds of times
                                         per large write (live 2026-07-24: 2,826 frames in
                                         one section); structure-anchored on
                                         `<size> · <N>s[ elapsed]`, prose mentions are kept
 ╭──────…──────╮ │ >  ╰──────…──────╯   the pending-input box
 ↑ to edit · ctrl-s to steer immediately     input footer (0.28.1 wording: "steer immediately")
 @: mention files | ! to run a shell command   input hints row
 ✦ Use Kimi K3 with High thinking effort …     upsell tip — SAME ✦ marker as a user prompt!
   Run /model to switch to K3 …                upsell follow line
 │  ▐█▛█▛█▌  Welcome to Kimi Code!             welcome box (+ Directory:/Session:/Model:/Version:)
```

## 8. Asking state (AskUserQuestion open)

Settled shape is §1 (`● Collected your answers` + `Q` + `- answer`) — the conversation's own
record of the Q&A, KEPT. The OPEN dialog's rows are CHROME and drop: the `? <question>`
prompt row, the `→ [1] …` / `[2] …` option rows, the picker footer (`↑↓ select … esc cancel`
/ `↑/↓ select … ↵ confirm`), `Ready to submit your answers?`, the `<tab>   Submit` header, and
a bare `question` label (dropped only with picker evidence in the capture). The goal-approval
dialog adds the `▶ Approve CreateGoal?` title, its numbered options (`1. Switch to Auto and
start` / `2. Keep YOLO and start` / `3. Do not start`) with their fixed description sentences,
and the `Done when: …` field. A cancelled approval prints the system notice
`Tool "<name>" was not run because the approval request was cancelled.` — chrome.
Detection of the asking STATE itself goes through `holo_terminal`'s asking
machinery (same `visual_state=waiting` / `❓ needs you` surface claude uses) and must
be gated so claude/codex patterns are untouched.

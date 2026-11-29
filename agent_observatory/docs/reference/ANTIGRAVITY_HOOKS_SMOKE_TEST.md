# Antigravity hooks — the smoke test nobody had run

**Run 2026-08-12_0004 · measured on this box, 2026-08-12 · `agy` 1.1.12 (not 1.1.10 — re-derived)**

The 2026-08-07 crew research named "Antigravity hooks + transcript" as one of four things to
**smoke-test against a live invocation before any recorder depends on them**, and named the hook
payload's `conversationId` / `workspacePaths` / `transcriptPath` as "exactly the session-to-pane
binding the vendor lane is being built to INFER". Nothing had ever been run. Three documents
treated the lane as promising and none of them had a measurement.

It has now been run. **Hooks fire. All three fields are there. Two more are there that the research
did not name, and one of the three is EMPTY unless you ask for it.**

---

## 1. What the run was

One `agy --print` invocation in a throwaway workspace, with a `hooks.json` whose every handler
appends its stdin payload verbatim to an NDJSON side log and returns the contract's expected
stdout. Handlers registered for `PreToolUse`, `PostToolUse`, `PreInvocation` and `Stop`; the prompt
forced exactly one tool call (`echo`).

**The instrument was validated before the run, and it caught a real bug.** The first recorder had a
double stdin redirection, so a known-good payload piped into it produced NOTHING in the log. Had it
gone straight to the live run, the result would have read as "hooks do not fire" — §0's defect,
reached in about ninety seconds. The known-good check is in the record below.

## 2. The answer

| Question | Answer |
|---|---|
| Does `PreToolUse` fire? | **Yes** — before the tool, with the tool call in the payload |
| Does `PostToolUse` fire? | **Yes** — after it, with an `error` field and an enriched tool call |
| `PreInvocation` / `Stop`? | **Yes** — both, `PreInvocation` once per model call |
| `conversationId`? | **Yes** — `00000000-0000-4000-8000-000000000001` |
| `transcriptPath`? | **Yes** — and it points at `transcript_full.jsonl`, not the compact one |
| `workspacePaths`? | **Present but `[]`** in a bare `--print` run. Populated with the real path when the workspace is declared with `--add-dir` |
| Is a `PreToolUse` decision honoured? | **Yes** — `{"decision": "allow"}` was returned and the tool ran |

Two fields the research did not name are also in every payload:

* **`artifactDirectoryPath`** — `~/.gemini/antigravity-cli/brain/<conversationId>`, the directory
  the transcript lives under.
* **`modelName`** — `gemini-3.6-flash-high`. **This is antigravity's model, live.** The matrix has
  antigravity as the one CLI whose model is not recordable at all (measured again on this run: 0 of
  its transcript files carry a model-shaped key at any depth — 169 files before this test ran, 174
  after, because these five runs created conversations of their own). The hooks surface has it.

### The side log, quoted

```json
{"event": "PreInvocation", "payload": {"conversationId": "00000000-0000-4000-8000-000000000001",
 "workspacePaths": [], "transcriptPath": "/home/user/.gemini/antigravity-cli/brain/00000000-0000-4000-8000-000000000001/.system_generated/logs/transcript_full.jsonl",
 "artifactDirectoryPath": "/home/user/.gemini/antigravity-cli/brain/00000000-0000-4000-8000-000000000001",
 "modelName": "gemini-3.6-flash-high", "invocationNum": 0, "initialNumSteps": 1}}
{"event": "PreToolUse", "payload": {"conversationId": "0eeb8d9b-…", "workspacePaths": [], "stepIdx": 3,
 "toolCall": {"name": "run_command", "args": {"CommandLine": "echo HOOKPROBE_GLOBAL_ROOT",
 "Cwd": "/home/user/.gemini/antigravity-cli/scratch", "WaitMsBeforeAsync": 2000}}, …}}
{"event": "PostToolUse", "payload": {"conversationId": "0eeb8d9b-…", "stepIdx": 3, "error": "",
 "toolCall": {"name": "run_command", "args": {…, "toolAction": "Running echo command",
 "toolSummary": "Echo hookprobe"}}, …}}  // error is "" on success
{"event": "PreInvocation", "payload": {"invocationNum": 1, …}}
{"event": "Stop", "payload": {"terminationReason": "NO_TOOL_CALL", "fullyIdle": true,
 "executionNum": 0, "error": "", "conversationId": "0eeb8d9b-…", …}}
```

With `--add-dir <ws>`, every payload carries
`"workspacePaths": ["/srv/example/agent_observatory_clone/.train-scratch/2026-08-12_0004-hooks/ws"]`.

## 3. THE FINDING THAT COST THE FIRST RUN: `.agents/hooks.json` is not the global path

The research, and this card, both say `.agents/hooks.json`. **A `hooks.json` at `~/.agents/` is
never read**, and neither was the one in the workspace's `.agents/` on a bare run:

```
hooks_manager.go:53] loaded 0 named hooks from 0 hooks.json file(s)     # ~/.agents + <ws>/.agents
hooks_manager.go:53] loaded 1 named hooks from 1 hooks.json file(s)     # ~/.gemini/config/
hooks_manager.go:53] loaded 1 named hooks from 2 hooks.json file(s)     # + <ws>/.agents, with --add-dir
```

The CLI's customization roots, from the documentation embedded in the binary itself:

1. **Workspace project** — hierarchical discovery walking up from the CWD to the repository root.
   The workspace's `.agents/hooks.json` was found only once the workspace was DECLARED with
   `--add-dir`; running inside the directory was not enough.
2. Declared configurations (`skills.json` / `plugins.json`).
3. **Global discovery — `~/.gemini/config/`**, which is where `hooks.json` sits beside the
   `mcp_config.json` and `skills/` that already exist on this box. Not `~/.agents/`.

`~/.agents/` is where the OTHER CLIs on this box keep their skills. The two are unrelated, and a
recorder written from the research note would have installed its config into a directory antigravity
never reads and concluded the surface does not work.

Merging is confirmed too: two files declaring the same hook NAME merge into one named hook whose
handlers run **sequentially** — every event fired twice in the two-file run.

## 4. rs#1's "no mention of hooks at all" is resolved

A researcher fetched antigravity.google's docs directly and found no mention of hooks; the synthesis
blamed JS rendering and left it open. The answer is simpler: **the documentation ships inside the
binary.** `agy` embeds the full `# Lifecycle Hooks (hooks.json)` reference — file format, the five
event types, the matcher regex rules, handler fields, and the per-event stdin/stdout contract. It
is not on the website; it is in the 202 MB executable, and `strings` finds it.

## 5. The contract, as the binary states it

* Config: one `hooks.json` per customization root. Top-level keys are hook NAMES; each maps to
  `enabled` plus any of `PreToolUse`, `PostToolUse`, `PreInvocation`, `PostInvocation`, `Stop`.
* `PreToolUse` / `PostToolUse` take a `matcher` regex over the tool name and wrap handlers in a
  `hooks` list; `PreInvocation` / `PostInvocation` / `Stop` take a flat handler list.
* Handlers: `{"type": "command", "command": "…", "timeout": 30}` — run via `sh -c`, working
  directory is the directory containing `hooks.json`, `~` expanded.
* stdin is a JSON object, stdout must be one. **All keys are camelCase (protojson).**
* `PreToolUse` stdout may carry `decision` (`allow` / `deny` / `ask` / `force_ask`), `reason`,
  `permissionOverrides`, and `overwrite` (a shallow merge into the tool call's args — the modified
  call is what runs and what is recorded). `PostToolUse` expects `{}`. `PreInvocation` may return
  `injectSteps`.

## 6. What this means for the vendor lane — and what it does NOT mean

**It is a LIVE typed surface, so §1 does not bar it.** The standing decision bars post-hoc buckets
from being primary or an identity source; a hook fires during the session, is emitted by the CLI
itself, and hands over the conversation id at the moment of the step. That is categorically
different from reading a transcript afterwards.

**It answers the binding question directly for antigravity.** The vendor lane infers which session
belongs to which pane by matching prompt prefixes against the input ledger, and refuses when two
sessions collide — 21% of codex sessions share a first prompt after filtering. A hook payload does
not infer: it states `conversationId`, and with `--add-dir` it states the workspace path too.

**Three things it is not, all of them measured here rather than assumed:**

1. **`workspacePaths` is empty unless the workspace is declared.** The one field that maps a
   session to a directory is `[]` in the default headless invocation. Any recorder built on it must
   control the invocation, not merely observe one.
2. **It is antigravity-only.** The other seven CLIs on this box have their own mechanisms; nothing
   here transfers. This retires the antigravity question and only that one.
3. **The hook does not carry the operator's prompt.** `PreInvocation` carries counters, not text.
   The ledger remains the only record of what a person typed, which is the asymmetry the whole
   binding design rests on.

## 7. Reproduce it

```bash
mkdir -p /tmp/agyhooks/log
cat > ~/.gemini/config/hooks.json <<'JSON'
{"smoke": {
  "PreToolUse":  [{"matcher": "*", "hooks": [{"command": "/tmp/agyhooks/rec.sh PreToolUse"}]}],
  "PostToolUse": [{"matcher": "*", "hooks": [{"command": "/tmp/agyhooks/rec.sh PostToolUse"}]}],
  "PreInvocation": [{"command": "/tmp/agyhooks/rec.sh PreInvocation"}],
  "Stop":          [{"command": "/tmp/agyhooks/rec.sh Stop"}]}}
JSON
# rec.sh: appends {"event": $1, "payload": <stdin>} to the log, prints {"decision":"allow"} or {}
agy --dangerously-skip-permissions=true --add-dir "$PWD" \
    --print "Run exactly one shell command: echo PROBE — then reply with the single word done."
rm ~/.gemini/config/hooks.json          # restore: none existed before
```

`--print` takes the prompt as its VALUE; `agy --print --other-flag "prompt"` silently sends
`--other-flag` as the prompt and answers it. Two runs were lost to that before the flag was right.

## 8. The homes this touched, and the proof they are back

### 8.0 A CORRECTION TO THIS SECTION, because its first version stated something false

It said: *"no `hooks.json` existed anywhere under any of the nine CLI homes"*, and quoted a `find`
returning **0 in every one**. That is wrong, and the reason is worth more than the fix: the `find`
that produced it carried `-maxdepth 4`, and **fourteen** `hooks.json` files live deeper than that.
The bound was in the command and not in the sentence, so a true statement about depth ≤ 4 was
written down as an unconditional one. Caught by the auditor re-running it without the bound.

None of the fourteen is at an antigravity customization root, so the smoke test's premise — that
this surface was UNCONFIGURED here and had never been exercised — survives intact. But "the
premise still holds" is not the same claim as the one that was made, and only the narrow one is
provable. Both are stated separately below.

### 8.1 The real baseline: fourteen plugin-bundled `hooks.json`, none of them antigravity's

Every one belongs to a PLUGIN bundle — Claude-Code-style plugin packs, cached by three different
CLIs — and none sits in a directory antigravity discovers:

```
2026-06-16 11:51:28  2f57255…  ~/.grok/marketplace-cache/…/plugins/learning-output-style/hooks/hooks.json
2026-06-16 11:51:28  a1cf22c…  ~/.grok/marketplace-cache/…/plugins/security-guidance/hooks/hooks.json
2026-06-16 11:51:28  cd60eab…  ~/.grok/marketplace-cache/…/plugins/ralph-loop/hooks/hooks.json
2026-06-16 11:51:28  d60651c…  ~/.grok/marketplace-cache/…/plugins/hookify/hooks/hooks.json
2026-06-16 11:51:28  f941ced…  ~/.grok/marketplace-cache/…/plugins/explanatory-output-style/hooks/hooks.json
2026-07-14 09:33:06  3607563…  ~/.codex/.tmp/plugins/plugins/replayio/hooks.json
2026-07-14 09:33:06  b00ad20…  ~/.codex/.tmp/plugins/plugins/figma/hooks.json
2026-07-23 21:27:00  a4b11a0…  ~/.grok/marketplace-cache/…/plugins/claude-security/hooks/hooks.json
2026-08-12 18:53:44  2f57255…  ~/.claude/plugins/marketplaces/claude-plugins-official/…/learning-output-style/…
2026-08-12 18:53:44  a1cf22c…  ~/.claude/plugins/marketplaces/claude-plugins-official/…/security-guidance/…
2026-08-12 18:53:44  a4b11a0…  ~/.claude/plugins/marketplaces/claude-plugins-official/…/claude-security/…
2026-08-12 18:53:44  cd60eab…  ~/.claude/plugins/marketplaces/claude-plugins-official/…/ralph-loop/…
2026-08-12 18:53:44  d60651c…  ~/.claude/plugins/marketplaces/claude-plugins-official/…/hookify/…
2026-08-12 18:53:44  f941ced…  ~/.claude/plugins/marketplaces/claude-plugins-official/…/explanatory-output-style/…
```

**SIX OF THEM CARRY AN MTIME INSIDE THIS RUN'S WINDOW, AND THIS TEST DID NOT WRITE THEM.** Said
plainly because an mtime inside the window is exactly what a violation would look like, so it has
to be accounted for rather than waved past:

* All six are the `~/.claude/plugins` marketplace cache, and they are not alone —
  **431 files under `~/.claude/plugins` share the same one-second mtime, 18:53:44**. That is a
  marketplace refresh by the Claude Code CLI this coder pane runs inside, doing its own
  housekeeping.
* It happened **39 minutes before** the first hooks work (19:32) and in a directory this test never
  names. Nothing in the recorder, the configs or the `agy` runs goes near `~/.claude`.
* Their CONTENT is unchanged by it: each of the six is **byte-identical by sha256** to grok's
  older cached copy of the same plugin (2f57255…, a1cf22c…, a4b11a0…, cd60eab…, d60651c…,
  f941ced… all appear twice in the listing above). The refresh rewrote the same bytes.

### 8.2 The narrow claim, which is the one that matters, and which IS provable

Antigravity discovers `hooks.json` at three places (§3). At all three, before and after:

```
~/.gemini/config/hooks.json                    absent before · created 19:36 · deleted 19:38 · absent
~/.agents/hooks.json                           absent before · created 19:32 · deleted 19:38 · absent
<throwaway workspace>/.agents/hooks.json       created 19:32 · KEPT, outside every CLI home
```

Three configs were created, not two: the third is in the throwaway workspace under
`.train-scratch/` and is deliberately kept as evidence — it is not inside any CLI home or any
worktree. The two that were inside CLI homes are gone, and every remaining entry in both
directories is byte-identical in name, size and mtime to the pre-run listing:

```
~/.agents            skills 4096 2026-04-25_13:59                       (only entry, unchanged)
~/.gemini/config     .migrated 0 2026-06-18_11:57 · config.json 95 2026-07-01_18:46
                     mcp_config.json 510 2026-06-18_11:58 · projects 2026-07-08_17:59
                     skills 2026-06-18_11:58                            (all unchanged)
```

The containing directories' own mtimes moved, which is unavoidable when a file is created and
removed inside them; no file in either was altered.

### 8.3 Re-check it without the bound that caused the error

```bash
# the whole set, no depth bound — expect the FOURTEEN plugin bundles above and nothing else
find ~/.gemini ~/.agents ~/.antigravity ~/.codex ~/.claude ~/.grok ~/.qwen ~/.kimi ~/.hermes \
     -name hooks.json -printf '%TY-%Tm-%Td %TH:%TM  %p\n' 2>/dev/null | sort
# the claim that matters — antigravity's three discovery roots, expect ABSENT at all three
ls ~/.gemini/config/hooks.json ~/.agents/hooks.json 2>&1
```

The side logs, the recorder and the throwaway workspace are under
`/srv/example/agent_observatory_clone/.train-scratch/2026-08-12_0004-hooks/` — outside every
worktree, per the standing convention for scratch trees, and gitignored since this run.

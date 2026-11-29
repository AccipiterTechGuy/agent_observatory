---
name: crew-deck
description: Start a multi-agent crew on the Agent Observatory's Crew Deck from the shell. You turn the user's directions into a goal file, confirm the crew with them, and run one CLI (crewctl) that spawns an autonomous agent for each role and briefs it. The crew then works live on the Observatory's /crew page. Use when the user says "start a crew", "spin up a crew", "run a crew to …" or "build X with a crew".
---

# crew-deck — start a Crew Deck crew from the shell

A **crew** is a team of coding agents, each with one fixed role (planner, researcher, coder,
polisher, tester, auditor, supervisor, integrator, documenter, synthesizer), working one goal
together in a shared git workspace. The running Agent Observatory orchestrates the crew. You do
not join it: you start it for the user, then point them to the **Crew Deck** (`/crew`) to watch.

Everything goes through **one CLI**, `crewctl`. It talks to the running Observatory over loopback
HTTP, through the same `/api/crew` the web page uses, so every crew you start is driven by the
Observatory's own orchestrator and shows up live on the page.

## Requirements

- The Agent Observatory is installed and running (dashboard at `http://127.0.0.1:8131` by
  default).
- The agent CLIs you want in the crew (Claude Code, Codex, …) are installed and signed in.

## Find the suite root first

`crewctl` lives at `$SUITE_ROOT/agent_observatory/bin/crewctl`, where `$SUITE_ROOT` is the
Observatory checkout that holds `suitectl.py`. **Resolve it at the start of every session, on
every machine:**

```bash
# suite-root resolver — identical in every skill of this suite (tests/test_skills_portable.py)
# Suite root = the checkout that holds suitectl.py. First match wins:
#   1. $AGENT_SUITE_ROOT                     set it when the checkout lives anywhere else
#   2. ~/Projects/agent_observatory          a clone in ~/Projects
#   3. ~/agent_observatory                   a clone in the home folder
SUITE_ROOT="${AGENT_SUITE_ROOT:-}"
for d in "$HOME/Projects/agent_observatory" "$HOME/agent_observatory"; do
  if [ -z "$SUITE_ROOT" ] && [ -f "$d/suitectl.py" ]; then SUITE_ROOT="$d"; fi
done
if [ -f "$SUITE_ROOT/suitectl.py" ]; then
  export SUITE_ROOT; echo "suite root: $SUITE_ROOT"
else
  echo "suite root NOT FOUND (tried: ${SUITE_ROOT:-the known locations}) - ask the user where the checkout is" >&2
  unset SUITE_ROOT
fi
```

```bash
CREWCTL="$SUITE_ROOT/agent_observatory/bin/crewctl"
```

- **Never guess the root.** If the block prints `NOT FOUND`, ask the user for the checkout path
  and run it again with `AGENT_SUITE_ROOT=/that/path`. A wrong `AGENT_SUITE_ROOT` is reported,
  never silently replaced by another checkout.
- **Shell variables do not survive between separate tool calls** in most agent harnesses. Run the
  resolver once, read the `suite root:` line, then either start each later command block with the
  block above or write the printed path out literally. Every `$SUITE_ROOT` below means that path.
- **`crewctl` runs from the suite's `agent_observatory/` folder, not from your directory**, so a
  relative `--goal-file` or `--briefing` path is looked up there. Always pass absolute paths
  (`"$PWD/crew_goal.md"`), as the examples below do.

## Safety

> Crew agents are launched with their CLI's auto-approve flags (for example
> `claude --dangerously-skip-permissions`, `codex --dangerously-bypass-approvals-and-sandbox`)
> so the crew can run unattended. Start a crew only on a machine and project where the user
> accepts that. The agents work in an isolated git worktree, either a throwaway sandbox or a
> worktree branched off the repo given with `--repo`; the user's live tree is never edited in
> place.

Starting a crew is like handing real work to several unattended engineers. Start one only for a
well-scoped, clearly stated goal, encourage the user to watch `/crew` while it runs, and have them
review the result before they merge it.

---

## Protocol — when the user says "start a crew to do X"

### 1. Write the goal file

Turn the user's request into a short, concrete goal with acceptance criteria and **write it to
`crew_goal.md`** in the current directory: a few lines, the goal and how you would know it is
done. For example:

```markdown
# Goal
Build a small worm (snake) game in worm.py — arrow-key movement, food, growth, game-over.

# Acceptance
- runs with `python worm.py` without a traceback
- the worm grows when it eats food and dies on a wall or self collision
```

Every agent is briefed with this goal, so it should read as a clear task, not as a transcript of
the chat.

### 2. Ask which agent runtime to use

**Ask the user which runtime the crew should run on.** Do not assume. `crewctl runtimes` is the
live truth: anything it marks `ready` can be launched, and anything marked placeholder fails
cleanly at spawn.

| Runtime | Launched as | Notes |
|---|---|---|
| `claude` | `claude --dangerously-skip-permissions` | The default. |
| `codex` | `codex --dangerously-bypass-approvals-and-sandbox` | |
| `opencode` | `opencode` | Unattended only when `~/.config/opencode/opencode.json` has `"permission": "allow"` (there is no CLI flag). Without it, opencode asks at every tool use and the crew blocks. Check the file before launching; never edit it yourself, the user decides. |
| `hermes` | `hermes --yolo --accept-hooks` | Skips command-approval and hook prompts; a small denylist of catastrophic commands stays blocked. |
| `kimi` | `kimi --auto` | Tends to make one commit near the end, so a quiet worktree is not a stall. It can think for long stretches: respect explicit wait times instead of nudging it. |
| `qwen` | `qwen --yolo` | |
| `antigravity` | `agy --dangerously-skip-permissions` | |
| `grok` | `grok --always-approve` | |
| `local` | the Observatory's local-model agent | For local-LLM arena crews, rarely for general work. Linux only: its jail needs bubblewrap, so on macOS or native Windows the spawn fails instead of running unjailed. |

The runtime can be set **per role**: `--runtime` is the default and
`--role-runtime CO=claude,AU=codex` overrides single roles. A good split is one model family for
the build roles and another on the audit gate, so the audit is an independent second opinion.
Confirm the per-role mapping with the user; the preview in step 4 makes it explicit.

### 3. Pick the preset

Run `crewctl presets` to list the presets, then map the request to one. What matters most is the
**shape of the goal**:

- A small fix or a single deliverable → **S1** (coder and auditor pair).
- A single feature done in one pass → **S5** (plan → code → polish → test → audit), the default.
- **A multi-phase goal** ("do phases 1–5", "implement the whole plan", a staged migration) →
  no preset loops across phases on its own. Run **S5 once per phase**, each run starting from
  the previous run's branch, with each phase's goal briefed explicitly.
- **Research** ("find out about X", "compare the options", a decision-grade report with no
  code) → **R8** (Research Pair) or **R9** (Research Swarm: several researchers and a dedicated
  synthesizer). The deliverable is Markdown in a new session folder under `Research_from_Crew/`.

> **Every S preset is one linear pass.** The only loop is rework when a gate answers NEEDS_FIX,
> FAIL or REJECT, and a clean PASS at the final gate means DONE. Point S5 at a five-phase goal
> and it stops after phase 1.
>
> **Say the research codes as R8 and R9.** Every preset owns a unique digit, so S2 (a coding
> pipeline) cannot be mistaken for a research crew. The old codes R1 and R2 still resolve for
> existing crews; never use them to start one.

### 4. Ask where the crew should work

**Never assume the workspace.** Ask the user explicitly, whatever the runtime:

- **Throwaway sandbox** (no `--repo`): an isolated worktree, discarded when done. For
  experiments, scratch builds and anything not tied to a real project.
- **A real repo** (`--repo /path/to/repo`): the crew branches a worktree off that repo's `HEAD`
  and lands the work on a branch for the user to review and merge. The live tree is never edited
  in place.

If they choose a repo, take its absolute path, show it on the `repo:` line of the preview, and
pass it as `--repo` at launch. Do not launch until they have answered.

### 5. Preview the crew and get a yes

**Always show the crew as a table before launching**, so the user sees which agent plays each
role, above all the coder, before anything spawns. This is the step that catches "I wanted
Claude to build and Codex only to audit, but the whole crew launched on one runtime." Resolve the
preset's roles (from `crewctl presets`) and the runtime of **each** role (`--runtime` plus any
`--role-runtime` overrides), then show:

```
Crew preview — confirm before launch
  preset:  S4  Code→Test→Audit→Supervise (one linear pass)
  repo:    ~/projects/my-app   (isolated worktree off this repo)
           — or —  throwaway sandbox (no --repo)
  goal:    crew_goal.md

  ROLE  AGENT (runtime)   JOB
  ──    ───────────────   ────────────────────────────────────
  CO    claude            coder — writes the code            ◀ builder
  TE    claude            tester — writes and runs the tests
  AU    codex             auditor — independent second-model gate
  SU    claude            supervisor — final check, signs off PASS
```

Name every role. If a preset repeats a role, list each pane on its own line (for example
`RS#1 claude`, `RS#2 claude` for R9's researchers). If the user changes the mapping, apply it with
`--role-runtime` and **show the table again**. Launch only after they confirm.

### 6. Start the crew

```bash
# SUITE_ROOT: run the resolver block from the top of this skill first (same shell)
CREWCTL="$SUITE_ROOT/agent_observatory/bin/crewctl"

# throwaway sandbox (no --repo):
"$CREWCTL" start \
  --preset S5 --goal-file "$PWD/crew_goal.md" --runtime claude

# or a real repo: the work lands on a branch off its HEAD
"$CREWCTL" start \
  --preset S5 --goal-file "$PWD/crew_goal.md" --runtime claude \
  --repo ~/projects/my-app
```

Useful flags:

- `--goal "…"`: an inline goal (wins over `--goal-file`).
- `--role-runtime CO=claude,AU=codex`: per-role runtime overrides.
- `--role-model CO=opus:high`: the model and effort a Claude or Codex role **starts** on
  (`model[:effort]`; a base code such as `RS` covers `RS#1` and `RS#2`). It is checked against
  the calibrated model list before anything spawns. Use it instead of typing `/model` into a
  running Claude pane, which Claude Code saves as the user's default for every new session.
- `--repo /path/to/repo`: work in a git worktree off that repo (omit it for a throwaway sandbox).
- `--briefing CO="$PWD/plan.md"`: attach an extra brief for a role (repeatable; use an absolute
  path, see above).

`crewctl` creates the crew (a fresh agent for each role, in the workspace), prepares and briefs
every pane, and starts the engine loop. It prints the `crew_id`, the workspace and the `/crew`
URL.

### 7. Report back

Tell the user:

- the **crew_id** and what each role is doing;
- that they can **watch it live on `/crew`**, where the embedded terminals can be read and typed
  into, and that questions from the crew appear there or on the Terminal page;
- that a finished crew moves to **`/closed`** (history).

Then check on it as they wish:

```bash
# CREWCTL="$SUITE_ROOT/agent_observatory/bin/crewctl" (crewctl is not on PATH)
"$CREWCTL" status            # newest active crew
"$CREWCTL" status <crew_id>  # status, roles, log tail and each role's session id
"$CREWCTL" list              # all crews
"$CREWCTL" abort <crew_id>   # cancel a RUNNING crew and remove its worktree (ask first)
"$CREWCTL" close <crew_id>   # close the agent sessions of a crew that is no longer running
```

The session ids from `crewctl status` are the same ids shown in the `/crew` terminal headers, so
you and the user always mean the same pane.

You do **not** do the crew's work yourself: the spawned agents do it.

### 8. Clean up — ask first

A finished crew leaves its agent sessions open: the work is on the branch, and the user may still
want to read the panes. When the crew reaches DONE or BLOCKED, **ask the user whether to close
those sessions**, and name them (the ids from `crewctl status`). Either:

- you run `crewctl close <crew_id>`, which closes all of that crew's sessions, or
- the user closes them from the Terminal page.

Never close sessions without the user's go-ahead.

- `crewctl close` works on any crew that is no longer running (finished or aborted) and refuses
  a running one: abort it first.
- **`abort` does not close the panes.** It cancels the loop and removes the worktree, with any
  work not yet on a branch, so abort only with the user's go-ahead. The role sessions stay open. Full cleanup of a stuck crew is `crewctl abort <id>`, then
  `crewctl close <id>`.
- **Orphaned panes** that `close` and `abort` do not reach (for example after the Observatory was
  killed) can be closed through the pane daemon:
  `curl -X DELETE "http://127.0.0.1:8132/sessions/<session_id>?force=1"` (200 means closed). Take
  the session ids from `crewctl status <id>`.
- Do not use `pkill -f` on crew or agent processes from an agent's shell: it can kill your own
  command mid-run. Use the `DELETE` call above.

---

## Running it by hand

The user can skip the assistant entirely: write a `crew_goal.md`, then run
`"$SUITE_ROOT/agent_observatory/bin/crewctl" start --preset S5 --goal-file "$PWD/crew_goal.md" --runtime claude`.
The result is the same; this skill lets them say "start a crew to build X" and have you drive it.

## Troubleshooting

- `crewctl` cannot reach the Observatory: the server is not running. Start the whole suite with
  `"$SUITE_ROOT/start_suite.sh"`, or only the Observatory with
  `"$SUITE_ROOT/agent_observatory/restart_observatory.sh"` (or ask the user to).
- A runtime that prints "is a placeholder — not configured yet" is not wired up on this machine;
  use one that `crewctl runtimes` marks `ready`.

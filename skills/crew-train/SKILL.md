---
name: crew-train
description: Drive the Agent Observatory's Crew Train from the shell. Add a spec card to the /train board with trainctl, fit its loadout, seal it and, when the user asks, put it on the rails, where the conveyor engine runs it on one of up to three lanes (CO codes → AU audits → SU verifies). Also answers a run's questions for the user and resumes stopped runs. Use when the user says "put it on the train", "add a train card", "rail the card", "run the conveyor", or wants a card taken from the board to shipped.
---

# crew-train — drive the Crew Train from the shell

**Crew Train** is a board of job cards on the Agent Observatory's `/train` page. Each sealed card
is run by the **conveyor engine** with a crew of three seats: a coder (**CO**) builds it on its
own branch, an auditor (**AU**) tries to break it, and a supervisor (**SU**) verifies it.
Anything short of a pass goes back to the coder. The board runs one to three **lanes**, so up to
three cards can run side by side.

Crew Train is separate from the Crew Deck (`crewctl`, `/crew`, the `crew-deck` skill).

## Safety

> Every seat is launched with its CLI's auto-approve flags, the same commands Crew Deck uses
> (for example `claude --dangerously-skip-permissions`,
> `codex --dangerously-bypass-approvals-and-sandbox`, `hermes --yolo --accept-hooks`,
> `kimi --auto`), so a run works unattended. Use Crew Train only on a machine and project where
> the user accepts that. A run works in its own git worktree, `.train-worktrees/<run_id>` inside
> the card's repo, on branch `train/<run_id>`; the user's checkout is not edited while it runs.
> But when `merge_on_pass` and `push_on_merge` are on, a supervisor PASS merges that branch into
> the repo's checked-out branch and pushes it, with no human in between.

You act for the user, so **ask before anything that launches, changes or removes something**:
railing a card, resuming a run, switching coders, changing a switch or the lane count,
deleting a card, stopping a lane, restarting the Observatory, and closing panes. Reading is
always fine.

## Important: putting a card on the rails launches it

The Observatory has a built-in **autofeed**. When it is on, any card moved to `on_rails`
departs **by itself within seconds**, on every open lane, with no further confirmation and no
dry-run step.

- **Never `seal` and `move … on_rails` unless the user explicitly asked to launch this card.**
  `add`, `spec`, `loadout` and `seal` are safe. `move on_rails` can mean "go live now".
- **A dry run gates nothing.** `python -m conveyor_engine --once` only previews. If autofeed is
  on, the card already departed when you moved it; the preview's "nothing departs" line is true
  only while autofeed is off.
- **Read the switches first.** `trainctl settings` prints them all: `autofeed`, `merge_on_pass`,
  `push_on_merge`, `autoclose_panes`, `autoclose_delay_minutes`, `coder_switch_after`. With
  `merge_on_pass` and `push_on_merge` both on, **a supervisor PASS merges and pushes to the
  landing branch with no human in between.**
- **`trainctl stop` turns autofeed off for the whole board**, with `--lane N` as much as with
  `--all`. A stop is a switch change: the user must ask for it, and you tell them autofeed is
  now off.
- **Never change a switch on your own initiative**, not to make a flow "safer" and not as
  cleanup. Reading is always fine; changing needs the user's request. When they ask:
  `trainctl settings autofeed on|off` (also `merge-on-pass`, `push-on-merge`, `autoclose-panes`,
  `autoclose-delay <minutes>`, `coder-switch-after <1-5>`).

## Setup

| | |
|---|---|
| Dashboard | `http://127.0.0.1:8131/` (the `/train` page) |
| Pane daemon (ptyd) | `:8132` |
| Suite root | `$SUITE_ROOT`, the Observatory checkout that holds `suitectl.py` (resolve it below) |
| Install root | `<root>` = `$SUITE_ROOT/agent_observatory` |
| trainctl | `<root>/bin/trainctl` (talks to port `${OBSERVATORY_PORT:-8131}`) |
| Card store | `<root>/train/cards/*.json`; a card's spec text lives only in its JSON |
| Run ledgers | `$SUITE_ROOT/train_runs/` (gitignored, so this is the only copy) |

**Resolve the suite root at the start of every session, on every machine.** The checkout is not
in the same place everywhere.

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
# Always set this explicitly; do not rely on PATH or on the current directory
TRAINCTL="$SUITE_ROOT/agent_observatory/bin/trainctl"
```

- **Never guess the root.** If the block prints `NOT FOUND`, ask the user for the checkout path
  and run it again with `AGENT_SUITE_ROOT=/that/path`. A wrong `AGENT_SUITE_ROOT` is reported,
  never silently replaced by another checkout.
- **Shell variables do not survive between separate tool calls** in most agent harnesses. Run the
  resolver once, read the `suite root:` line, then either start each later command block with the
  block above or write the printed path out literally. Every `$SUITE_ROOT` below means that path.

## Pre-flight, every session

- **Both services must be up.** `python3 "$SUITE_ROOT/suitectl.py" status` must show `ptyd` and
  `observatory` running. Every seat is a pane of ptyd; start it with
  `python3 "$SUITE_ROOT/suitectl.py" start ptyd`. After a reboot nothing runs: start everything
  with `"$SUITE_ROOT/start_suite.sh"`. While ptyd is down or at its session cap, the departure
  pre-flight refuses every card: the card stays On Rails, `/train` shows "Departure refused by
  pre-flight", and autofeed retries about every 5 seconds, so it departs once ptyd answers. A
  card that went Blocked with "failed to spawn coder pane" is still sealed; once ptyd is up,
  `move <slug> on_rails` departs it again.
- **The switches can change at any time.** Read `$TRAINCTL settings` every session and never
  carry an assumption over from an earlier one. With autofeed off, a railed card just waits;
  drive it with step 3b below.
- **Know the landing branch.** A PASS merges into the branch the card's repo has **checked out**
  (runs are cut from its `HEAD`; a detached `HEAD` falls back to the repo's default branch).
  Check `git -C <repo> branch --show-current` before railing: that is where a PASS merges and
  pushes. **Before railing, tell the user the landing branch and whether `merge_on_pass` and
  `push_on_merge` are on**, so they know what a PASS will do.
- **Loadout lists come from calibration.** The model and effort lists for each agent are in
  `<root>/train/agent_config.json`, filled by the CALIBRATE action on `/train`, never by hand.
  Stale values fall back to `auto`. Calibration is fail-closed: a sign-in, quota, update or error
  screen returns `ok=false` and writes nothing, so read its reason and evidence rather than
  trusting the parsed models alone. Never update an agent CLI or hide its warnings just to make
  calibration pass. Reference:
  `$SUITE_ROOT/agent_observatory/docs/reference/TRAIN_CALIBRATION.md`.
- **Calibration at the start of every session: ask the user first.** Before you fit or rail the
  first card, ask the user: "Calibrate all provider CLIs, or only some?" and give them the list.
  Agent CLIs update themselves, and a short model name moves with them: on 2026-12-22 `opus` had
  become Opus 5.6 and `sonnet` Sonnet 5.6 while the stored list still read
  `opus, sonnet, fable, haiku`. Print the list with each agent's last calibration and models:
  ```bash
  python3 - "$SUITE_ROOT/agent_observatory/train/agent_config.json" <<'PY'
  import json, sys
  agents = json.load(open(sys.argv[1]))["agents"]
  for name, a in agents.items():
      when = (a.get("calibrated_at") or "never")[:16].replace("T", " ")
      print(f"{name:12} {when:16}  {', '.join(a.get('models') or [])[:70]}")
  PY
  ```
  The full agent list is `train_store.VALID_AGENTS` (run
  `.venv/bin/python -c "import train_store as t; print(t.VALID_AGENTS)"` in `agent_observatory/`);
  add any agent it lists that the printout lacks, marked `never`. Show that list, the agents the
  session's cards use, and the question; then calibrate exactly what the user picks (all, some, or
  none), one at a time.
  **All agents** (a few minutes; run it in the background), or put only the user's picks in the loop:
  ```bash
  for a in claude codex opencode antigravity hermes grok kimi qwen; do   # or only the user's picks
    curl -s -m 900 -X POST "http://127.0.0.1:${OBSERVATORY_PORT:-8131}/api/train/calibrate/$a" \
      | python3 -c "import sys,json; d=json.load(sys.stdin); print(sys.argv[1], 'ok=', d.get('ok'), d.get('models'), d.get('efforts'), (d.get('error') or '')[:160])" "$a"
  done
  ```
  **One agent only** (the user's pick, or a single agent the user asks for at any later point):
  ```bash
  a=claude   # the agent to calibrate: claude codex opencode antigravity hermes grok kimi qwen
  curl -s -m 900 -X POST "http://127.0.0.1:${OBSERVATORY_PORT:-8131}/api/train/calibrate/$a" \
    | python3 -c "import sys,json; d=json.load(sys.stdin); print(sys.argv[1], 'ok=', d.get('ok'), d.get('models'), d.get('efforts'), (d.get('error') or '')[:160])" "$a"
  ```
  Each call opens and closes its own scratch pane. A running lane is not disturbed (the lists
  are read at the next departure), but prefer a moment when no lane is departing.
  **Report the result to the user**, per agent: ok, the models added or removed, and which
  version each short name now means (read it from the result's `evidence` screen, e.g.
  `Opus 5.6` beside `opus`). **List every failure** (`ok=false`) with its reason (sign-in, quota,
  update or unrecognised screen). A failure changes nothing for that agent: its old list stays.
  Do not retry in a loop. Refit any sealed or railed card whose model is no longer listed before
  it departs. Commit a changed `agent_config.json` only when a list changed, not for a new
  `calibrated_at` alone.
- **After a Codex CLI upgrade**, the pre-flight can refuse every departure ("codex showed a
  screen the pre-flight does not recognize") while autofeed retries about every 95 seconds,
  opening a Codex pane each time. Move the card back to `loadout` to stop the loop, then look at
  one Codex pane's start screen before railing again.

**Restarting the Observatory** (only when the user asks).
`agent_observatory/restart_observatory.sh` restarts the Observatory only, not ptyd. Every lane's
conveyor engine runs inside the Observatory process, so restart only when no lane is departing
or running: `GET /api/train/state` must show
`lanes_state[*].running_card` all `null`. A card whose work changes the Observatory itself
restarts it through `bin/supervisor landing-check` and `queue-restart`, never by hand. Code
changes need a restart to reach the engine; calibration changes do not (they are read at
departure).

## Commands

- **`$SUITE_ROOT/agent_observatory/bin/trainctl`**: the board, over HTTP to the running
  Observatory (the same API the `/train` page uses).
- **`python -m conveyor_engine [--lane N]`**: the manual departure, needed **only when autofeed
  is off** (`--lane` defaults to 1; the lane must be open on the board). Run it from the real
  checkout's `agent_observatory/` folder so it sees the real `train/` store.

`trainctl` subcommands (see `trainctl <command> --help`):

| Command | Does |
|---|---|
| `list [--json]`, `show <slug> [--json]` | Read the board or one card |
| `add --title … --spec-file … [--repo]` | New card in Designing (`--spec "…"` for an inline spec) |
| `spec <slug> --spec-file …` | Replace a card's spec (or `--spec "…"`) |
| `short <slug> "name"` | Short label for the rail yard (28 characters at most) |
| `loadout <slug> ROLE=agent:model:effort …` | Fit the crew. Flags after the roles: `--track` (`none` or 1 to 8), `--repo`, `--switch-after` (1 to 5 or `default`). `CO2=…` adds a backup coder, `CO2=none` clears it |
| `seal <slug>`, `unseal <slug>` | Seal or unseal a card |
| `move <slug> <column> [--lane N]` | Move a card to `designing`, `loadout` or `on_rails` (`on_rails` can launch it) |
| `lanes [N]` | Read or set the lane count (1 to 3) |
| `stop --lane N --yes`, `stop --all --yes` | Stop one lane or every lane (also turns autofeed off) |
| `delete <slug> --yes` | Remove a card |
| `settings [key [value]]` | Read or change a switch (only when the user asks) |
| `rule <slug> "<ruling>"` | File the user's answer to a run's question |
| `resume <slug>` | Continue a card's stopped run |
| `switch-coder <slug> "<reason>"` | Hand a live run to the backup coder |

## The flow

```bash
# SUITE_ROOT: run the resolver block from "Setup" first (same shell)
TRAINCTL="$SUITE_ROOT/agent_observatory/bin/trainctl"

# 0. PRE-CHECK (every session, before step 3)
python3 "$SUITE_ROOT/suitectl.py" status   # ptyd AND observatory "running"
$TRAINCTL settings                         # autofeed, merge_on_pass, push_on_merge, ...
# + ask the user: calibrate all provider CLIs or which ones (list them); report failures

# 1. IDEA → DESIGNING (the title makes the slug; the spec is the goal the crew builds from)
$TRAINCTL add --title "countdown script" --spec-file goal.md
#   inline alternative: --spec "Build countdown.py: prints N..1 then LIFTOFF; --selftest verifies
#   the sequence headlessly, exit 0. Stdlib only, one file."
#   later edits: $TRAINCTL spec <slug> --spec-file goal.md

# 2. FIT the loadout (AGENT:MODEL:EFFORT per seat; leave a field out for auto; AGENT is never auto)
$TRAINCTL loadout countdown-script SU=claude:opus:high CO=claude:sonnet:auto AU=codex:auto:auto \
    --repo ~/my_project          # required to seal; the folder must exist
#   optional: --track 1..8       # see "Chains (tracks)" below
#   ARGUMENT ORDER: put ROLE=… right after the slug and flags after them.
#   `loadout <slug> --track 5 SU=…` fails ("unrecognized arguments"), and a command chain that
#   carries on would still seal and rail the card on the DEFAULT loadout, which autofeed departs
#   within seconds. Set --track in its own call, check `$TRAINCTL show <slug>` before `seal`,
#   and chain the steps with `&&`.

# 3. SEAL, then LAUNCH (only when the user asked; seal refuses a missing repo, move refuses an unsealed card)
$TRAINCTL seal countdown-script
$TRAINCTL move countdown-script on_rails      # with autofeed ON this DEPARTS the card
#   several lanes: add --lane N (1|2|3); cards on the same track share a lane, and the
#   server prints the lane the card really got

# 3b. ONLY if autofeed is OFF, depart it by hand:
cd "$SUITE_ROOT/agent_observatory"
PY=.venv/bin/python   # the Observatory's own venv (a bare `python` may not be on PATH)
$PY -m conveyor_engine --once --lane 1             # dry run: the pick and the full plan, no writes
$PY -m conveyor_engine --once --live --lane 1      # real: spawns the three seat panes
#   --live stays attached and drives the run to its end. Start it in the background and do not
#   kill it mid-run: a dead driver leaves the run active but undriven. One process per lane.

# 4. WATCH
$TRAINCTL show countdown-script                # status, verdict, run id
$TRAINCTL lanes                                # lane count; with 2+ lanes `list` tags cards "🛤 lane N"
tail -f "$SUITE_ROOT/train_runs/<run_id>/log.md"
```

Result: branch `train/<run_id>` in the card's repo, merged and pushed automatically if
`merge_on_pass` and `push_on_merge` are on, otherwise left ready for the user to merge.

## Chains (tracks)

Cards on the **same track** share one queue, ride **one lane** (a chain never splits across
lanes) and depart in order. Cards without a track are independent, and the board picks between
them. A card that hits a real `BLOCKER:` **freezes only its own track**, so a shared track gives
you both ordering and stop-on-failure for everything behind it.

```bash
for s in card-one card-two card-three; do
  $TRAINCTL loadout "$s" --track 3     # same track = one ordered queue (this UNSEALS, see the rules)
  $TRAINCTL seal "$s"
  $TRAINCTL move "$s" on_rails         # they queue: one departs, the rest wait
done
```

A card already In Progress cannot be given a track, because editing its loadout would unseal a
running card. So the running card never protects the chain behind it: if it blocks, the lane
frees and the first queued card departs anyway.

## Lanes: one to three parallel trains

`$TRAINCTL lanes` prints the count and `$TRAINCTL lanes 2` sets it (the same control as the
On Rails lamps on `/train`; change it only when the user asks). With one lane, cards run one at a time.

- **A lane departs only when it is free**: nothing departing, running or blocked on it, and no
  landing holding it. A stuck lane never stalls the others.
- **Placement**: `move <slug> on_rails --lane N`. A card whose track already rides a lane is
  placed on that lane (the CLI prints where it landed); a card without a track takes `--lane`, or
  the least-loaded lane when none is given. Raising the count spreads waiting cards of other
  tracks, one track per lane. Lowering it is refused while a lane being removed has a train
  departing or running; waiting cards on removed lanes move to lane 1.
- **Per-lane state never mixes.** Each lane has its own lock, status file and panes
  (`Train <lane> <role>`); every run has its own `train_runs/<run_id>/` with its `"lane"` in
  `run.json`.
- **Machine view**: `GET /api/train/state` gives `board.lanes`, each card's `lane`,
  `lanes_state[]` (per lane: `running_card`, `held`, `run_id`, `departing`, `waiting`,
  `landing_hold`) and `restart_pending`.
- **Restarts wait for every lane.** The Observatory never restarts while any lane is departing or
  running. While a restart is queued, no lane departs.
- **Give parallel cards their own repo or folder.** Each run merges into its repo's landing
  branch, so two lanes on one repo would merge into the same branch.
- **Stopping**: `$TRAINCTL stop --lane N --yes` stops only that lane (its card goes Blocked; its
  panes are told to stop and left open); `--all --yes` stops every lane. **Both turn autofeed off
  for the whole board.** Say so, and turn it back on only if the user asks.

## Rules the board and engine enforce

- **Moves you may make**: Designing ⇄ Loadout ⇄ On Rails only. In Progress, Blocked and Shipped
  belong to the engine; `trainctl` refuses them.
- **Editing unseals.** Any `loadout`, `--track` or `--repo` edit unseals the card, and so does
  moving a sealed card back to Designing or Loadout. **Seal again before `move on_rails`**, or
  the move is refused.
- **Repo path**: set it in Designing or Loadout (`--repo`); it is required to seal. A folder that
  is not a git repo is fine: the departure runs `git init` in that folder, never in a parent repo.
- **Blocked cards**: a gate's `NEEDS_FIX` shows the card as Blocked, with the verdict, while the
  coder reworks it, and the card returns on the next PASS. A real `BLOCKER:` or a timeout leaves
  the card Blocked and ends the run. These tokens count only at the start of a log entry; prose
  that mentions them never stops a run.
- **Blocker rulings.** The supervisor rules on every `BLOCKER:`: `blocker-real` (the run cannot
  succeed and ends), `blocker-overruled` (a false alarm; the run continues at the coder, at most
  once per run) or `blocker-hold [--to CO|SU] "<question>"` (real, but the user can clear it: the
  run is **held** for them, see below).
- **`delete <slug> --yes`** removes a card (only when the user asks). Slugs come from the title and cannot be renamed: to
  retitle, delete the card and add it again.

## When the crew needs the user: rulings and resume

Some questions only the user can answer: a missing permission, a choice between options, an
account or credential the crew must not touch. For these the run **holds** and waits for the
user's **ruling** instead of failing.

- **How a run gets held**: the supervisor rules `blocker-hold` on a blocker, or any seat asks the
  user directly with `bin/<role> question --operator "<question>"`. A plain `QUESTION:` keeps its
  normal routing and never pauses the run.
- **A held run is waiting, not dead.** The card shows Blocked with the verdict
  `WAITING FOR OPERATOR: <question>`, but the run is alive: it keeps its lane (which departs
  nothing else meanwhile) and its panes, and waits with no turn timeout. Only the user-wait cap
  ends it (`OBSERVATORY_CREW_OPERATOR_WAIT_TIMEOUT_S`, 24 hours by default), and the verdict then
  says so. In the machine view the lane shows `held: true`. A held lane is not idle, so do not
  restart the Observatory by hand.
- **Answering**: `$TRAINCTL rule <slug> "<the decision>"` adds exactly one entry,
  `OPERATOR RULING (<slug>): <the decision>`, to the card's last run. A held run picks it up
  within one poll: the ruling goes word for word to the seat the hold named (the coder by
  default; a supervisor's own question comes back to the supervisor), then the run continues as
  normal. Refused for a card that never ran, an empty ruling or a shipped run.
  On `/train` the Blocked card has the same controls: **⚖ Rule & continue** for a held run (with
  one-click answers when the question offers options) and **▶ Resume run** for a run that ended.
- **Ruling on the user's behalf.** When the user answers a held run to **you** in chat ("tell it
  A", "it's fine, continue"), file it yourself with `$TRAINCTL rule <slug> "<their decision>"`
  instead of handing them a command. First read the question (`$TRAINCTL show <slug>`) so the
  ruling answers what was asked. Quote their words and say what they authorize, for example
  `OPERATOR RULING: "A — prove it on a test port first" (relayed from the user in chat)`, then
  show them the exact entry. If their message does not clearly pick an option, ask; never guess.
  This applies only to an assistant the user talks to directly. A crew seat (a CO, AU or SU pane)
  never files an `OPERATOR RULING`, even when the user types into its pane: it logs what the user
  said and asks them to answer from the card or through you.
- **Resuming a run that ended**: `$TRAINCTL resume <slug>` continues the card's last run on its
  own run id, worktree and branch, reattaching live panes and respawning closed ones with their
  briefing. It starts from the newest actionable log entry: a gate's `NEEDS_FIX` or `FAIL` goes
  to the coder, an unused `OPERATOR RULING` goes to the seat the hold named, and with neither the
  supervisor re-checks and files a verdict. So on a stopped run the usual order is `rule`, then
  `resume`. It is refused, with the reason, unless the run ended Blocked, its worktree and branch
  still exist, the lane is free and no Observatory restart is pending. A resume drives real
  panes: **get the user's go first.**
- A held run whose driver stopped (for example an Observatory restart) is ended as Blocked when
  the Observatory starts again, and stays resumable.

## Backup coder (CO2)

A crew is fixed at departure. A loadout can name an **optional second coder** that takes over
when the first one cannot finish the card:

```bash
$TRAINCTL loadout <slug> CO=hermes:<local-model> CO2=claude:sonnet:high   # set it
$TRAINCTL loadout <slug> CO2=none                                        # clear it
```

- **When to add one**: a cheaper or local coder first (`CO`) and a stronger one as `CO2`. The run
  pays for the strong coder only if it is needed. A card without a CO2 runs exactly as before.
- **Keep CO2 off the auditor's model.** `seal` and the `/train` editor warn when CO2 and AU are
  the same agent and model, because the auditor would then check its own model's work.
- **Automatic switch**: a card with a CO2 switches by itself when the gates would send the work
  back more than `coder_switch_after` times (1 to 5, default 2: the third send-back goes to CO2).
  Set it board-wide in Settings or with `trainctl settings coder-switch-after N`, or per card
  with `trainctl loadout <slug> --switch-after 1..5|default`. A card's own number wins and is
  fixed once the card is on the rails.
- **Without a CO2 there is no switch and no rework cap.** `coder_switch_after` does nothing on a
  card without a CO2: the same coder reworks every `NEEDS_FIX` or `FAIL` until a gate passes,
  the supervisor rules, a real `BLOCKER:` is filed or the run is stopped. Never tell the user
  that such a card will move to a backup coder.
- **The auditor can switch sooner.** With a CO2 in the loadout, the auditor's briefing tells it
  to run `<run>/bin/auditor switch-coder "<reason>"` before filing its `NEEDS_FIX` when the coder
  keeps failing on the same problem. Once per run.
- **The user can switch too**: `$TRAINCTL switch-coder <slug> "<reason>"` hands the live run to
  CO2 at the next coder step (refused without a CO2, after a switch, or once the run is over). It
  changes a live run: get the user's go.
- **What happens**: at the next coder step the engine stops coder 1's pane (left open for
  reading), opens CO2 (`Train <lane> CO2`) in the same worktree and branch, and briefs it with a
  takeover note carrying the reason and the last verdict. From then on every route to the coder
  goes to CO2. `coder_notes.md` is shared; coder 1's conversation is not.

## Reading the board as a machine

- `$TRAINCTL list` and `$TRAINCTL show <slug>`: statuses, loadout, verdict.
- `GET http://127.0.0.1:8131/api/train/state`: the whole board as JSON.
- Run files: `train_runs/<run_id>/` (`log.md`, `run.json`, the `bin/` verdict scripts). The
  workspace is `.train-worktrees/<run_id>` inside the card's repo, on branch `train/<run_id>`.
- **`train_runs/` is gitignored**: a run's ledger is its only copy.

## After a run

- Seat panes stay open for reading unless `autoclose_panes` is on (default delay 15 minutes).
  **Close them only with the user's go-ahead**, naming the session ids you will close. Close
  them by session id, never with `pkill`:
  `curl -X DELETE "http://127.0.0.1:8132/sessions/<session_id>?force=1"`
- With `merge_on_pass` off, Shipped means the branch is ready: the user merges `train/<run_id>`.

## Waiting on a run: `supervisor_status_tracker`

`agent_observatory/Tool/supervisor_status_tracker.py` follows a run's log and **exits as soon as
the run reaches a final state**, so you can wait on it instead of polling. It reads Crew Train,
Crew Deck and Space Hub runs alike.

```bash
TOOL="$SUITE_ROOT/agent_observatory/Tool/supervisor_status_tracker.py"   # finds its own checkout's runs
python3 "$TOOL" --list                          # recent runs, newest first, all systems
python3 "$TOOL" --latest --kind train           # follow the newest active train run (one lane;
                                                # with several lanes running, pass the run id)
python3 "$TOOL" <run_id> --kind train           # a specific run
python3 "$TOOL" --latest --quiet --timeout 3600 # final states only, one-hour budget
```

**Branch on the exit code**, not on the printed text:

| Code | Meaning |
|---|---|
| `0` | The supervisor filed `DECISION: PASS`: the run shipped |
| `1` | Final failure: a `BLOCKER:`, a supervisor `FAIL`, or the run was stopped |
| `2` | Timeout: nothing final within `--timeout` (still running) |
| `3` | Usage error, run not found, or an ambiguous run id |

**Silence is not success.** The tracker reports every final state, not only a pass.

**Run ids repeat across systems.** Crew Train, Crew Deck and Space Hub each number their own runs
per day, so one id can name three different runs. An ambiguous id is refused with the candidates
listed; pass `--kind train|crew|hub`.

The tracker only reads: it never writes to a run, a board or a daemon.

## Loadout recipes

Model names below are examples; use the ones your calibration lists (`$TRAINCTL show` and the
`/train` loadout editor show what is available).

- **Real work** (default): `SU=claude:opus:high CO=claude:sonnet:auto AU=codex:auto:auto`.
  **An auditor on a different model family is the independent check**; keep it.
- **Large, multi-pass cards**: a strong coder at maximum effort and an auditor from another
  family at high effort, with a strong supervisor.
- **Cheapest smoke test** (no independent gate: it checks the plumbing, not the code):
  `SU=claude:haiku:auto CO=claude:haiku:auto AU=claude:haiku:auto`, in its own empty repo outside
  the suite checkout (for example `git init -b main` in `~/train_lane_tests/<name>/` with one
  commit). A local bare `origin` only matters when `push_on_merge` is on.
- **Low-cost cards**: `SU=claude:opus:medium CO=claude:sonnet:auto AU=claude:sonnet:auto`, with
  the strongest model only on the judging seat.

## Cost and safety

- A live departure opens **real agent CLI panes** that spend real tokens. Get the user's go
  before railing. The board runs one live train per lane (an inter-process lock keeps a manual
  `--live` departure and autofeed from claiming the same card), but never drive the same lane
  from two places.
- A dry run is free and writes nothing, but it is a preview, not a gate (see the top of this
  skill).
- **The spec is the highest-leverage step.** A run does what the card says, unattended. If the
  card needs something the crew might hesitate to do, such as starting a service or testing
  against a live system, it must be written plainly in the spec as a standing permission, not
  as a later phase. **Write a standing permission only when the user grants it**: first tell them
  exactly what it lets unattended agents do, and put it in the spec in their words.

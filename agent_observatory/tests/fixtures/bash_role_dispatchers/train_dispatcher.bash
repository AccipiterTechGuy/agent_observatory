#!/usr/bin/env bash
# train dispatcher (generated) — DO NOT EDIT. Invoked via bin/<role> wrappers.
set -euo pipefail
DIR=""; ROLE=""; NAME=""
while [[ "${1:-}" == --* ]]; do
  case "$1" in
    --dir) DIR="$2"; shift 2;;
    --role) ROLE="$2"; shift 2;;
    --name) NAME="$2"; shift 2;;
    *) break;;
  esac
done
LOG="$DIR/log.md"; LOCK="$DIR/.train.lock"
OBS_ROOT="__OBS_ROOT__"   # the observatory's own repo (baked at generation)
ts() { date -Iseconds; }
# True iff this run's card repo IS the observatory's repo — the only runs whose landing restarts
# the observatory (and with it every lane's engine). An unreadable repo_root counts as yes.
obs_repo() {
  local repo
  repo="$(sed -n 's/.*"repo_root": *"\([^"]*\)".*/\1/p' "$DIR/run.json" 2>/dev/null | head -n 1)"
  [[ -z "$repo" ]] && return 0
  repo="${repo/#\~/$HOME}"
  [[ "$(realpath -m -- "$repo")" == "$(realpath -m -- "$OBS_ROOT")" ]]
}
emit() { # $1 = full text after the colon
  ( flock 9; printf '[%s] %s (%s): %s\n' "$(ts)" "$NAME" "$ROLE" "$1" >> "$LOG" ) 9>>"$LOCK"
}
# True iff the run has already SWITCHED to its second coder: a leading-token `CODER SWITCH:`
# entry from the auditor (`switch-coder`) or the operator (`trainctl switch-coder`).
switched() {
  grep -qE '^\[[^]]*\] [^(]*\((auditor|operator)\): CODER SWITCH:' "$LOG" 2>/dev/null
}
cmd="${1:-}"; shift || true
# A SWITCHED-OUT first coder speaks no more: once the ENGINE has acted on the switch (run.json
# records `coder_switch`) every coder route goes to coder 2, so nothing coder 1 writes may route
# anything (a late `done`, a blocker, an operator question). Keyed on run.json, not on the log
# line: a NEEDS_FIX filed BEFORE the switch still goes to coder 1, which must be able to answer.
if [[ "$ROLE" == "coder" && "$cmd" != "status" && "$cmd" != "" ]] \
   && grep -q '"coder_switch"' "$DIR/run.json" 2>/dev/null; then
  echo "train: this run switched to coder 2 — coder 1 is stopped; do not log anything more" >&2
  exit 2
fi
case "$cmd" in
  join)     emit "joined, ready.";;
  log)      emit "${1:-"(no text)"}";;
  done)
    # THE WORKER HANDOFF — the worker mirror of a gate verdict (the train's CO is the worker).
    # A non-gate role completes its turn ONLY on this line; anything it writes with `log` is a
    # progress note that advances nothing. The `DONE:` prefix is ANCHORED at the start of the
    # entry text, exactly like `DECISION:` / `BLOCKER:`, so prose mentioning it never counts.
    summary="${1:-}"
    [[ -z "$summary" ]] && { echo "usage: done \"summary of what you finished\"" >&2; exit 2; }
    emit "DONE: $summary";;
  verdict)
    kind="${1:-}"; reason="${2:-}"
    case "$kind" in
      PASS|NEEDS_FIX|FAIL) emit "DECISION: $kind — $reason";;
      *) echo "usage: verdict PASS|NEEDS_FIX|FAIL \"reason\"" >&2; exit 2;;
    esac;;
  blocker)  emit "BLOCKER: ${1:-"(no reason)"}";;
  blocker-real|blocker-overruled)
    # T4a SU adjudication — supervisor-only: the two rulings on an open BLOCKER.
    if [[ "$ROLE" != "supervisor" ]]; then
      echo "train: $cmd is a supervisor-only adjudication command" >&2; exit 2
    fi
    if [[ "$cmd" == "blocker-real" ]]; then
      emit "ADJUDICATION: REAL — ${1:-"(no reason)"}"
    else
      emit "ADJUDICATION: OVERRULED — ${1:-"(no ruling)"}"
    fi;;
  blocker-hold)
    # The THIRD ruling, supervisor-only: the blocker is REAL, but an operator ruling can clear it.
    # The run is HELD (card ⛔ "WAITING FOR OPERATOR", panes alive) until an `OPERATOR RULING`
    # entry lands; the ruling then goes VERBATIM to the role named here (--to CO|SU, default CO).
    if [[ "$ROLE" != "supervisor" ]]; then
      echo "train: blocker-hold is a supervisor-only adjudication command" >&2; exit 2
    fi
    to="CO"
    if [[ "${1:-}" == "--to" ]]; then to="${2:-}"; shift 2 || true; fi
    case "$to" in
      CO|SU) ;;
      *) echo "usage: blocker-hold [--to CO|SU] \"<what the operator must decide>\"" >&2; exit 2;;
    esac
    question="${1:-}"
    [[ -z "$question" ]] && { echo "usage: blocker-hold [--to CO|SU] \"<what the operator must decide>\"" >&2; exit 2; }
    emit "ADJUDICATION: HOLD (ruling goes to $to) — $question";;
  question)
    # `question --operator "<q>"` asks the OPERATOR (emits `QUESTION: OPERATOR: <q>`, exactly what
    # typing that prefix by hand gives): the engine HOLDS the run until an OPERATOR RULING lands,
    # instead of looping the pipeline. A plain question keeps its ordinary routing.
    if [[ "${1:-}" == "--operator" ]]; then
      q="${2:-}"
      [[ -z "$q" ]] && { echo "usage: question --operator \"what the operator must decide\"" >&2; exit 2; }
      emit "QUESTION: OPERATOR: $q"
    else
      emit "QUESTION: ${1:-"(no question)"}"
    fi;;
  landed)
    # LANDING GATE — supervisor-only: the landing checklist (merge/push/deploy-verify) is DONE.
    # Writes the .landed marker, which tells the pane-autoclose sweep there is nothing left to
    # protect: this run's panes (including this one) close on the next tick instead of at the
    # PANE AUTOCLOSE ceiling — and once they are closed the next queued card departs.
    # Refused before ✅ SHIPPED — a run still being driven has not landed anything. The ship is
    # recorded a few seconds after the PASS verdict lands, so wait for it rather than failing.
    if [[ "$ROLE" != "supervisor" ]]; then
      echo "train: landed is a supervisor-only command" >&2; exit 2
    fi
    shipped=0
    # The loop records the ship within a poll (CREW_POLL_S = 3s) of the PASS verdict, so a
    # supervisor that signs off immediately would otherwise lose the race. Wait it out rather
    # than fail. TRAIN_LANDED_WAIT_S is the ops/test door on that wait.
    for _ in $(seq 1 "${TRAIN_LANDED_WAIT_S:-60}"); do
      if grep -q '"status": "shipped"' "$DIR/run.json" 2>/dev/null; then shipped=1; break; fi
      sleep 1
    done
    if [[ "$shipped" != "1" ]]; then
      echo "train: this run has not SHIPPED — file your PASS verdict first, then run 'landed'" >&2
      exit 2
    fi
    date -Iseconds > "$DIR/.landed"
    emit "LANDED — landing checklist complete; this run's panes may close now (the next train departs once they do)."
    echo "landing signed off — your panes close on the next sweep; the next train departs once they are closed";;
  landing-check)
    # THE RESTART GUARD (belt + suspenders for the departure gate): is any OTHER run departing or
    # running right now, on ANY lane? The conveyor engine of every lane lives INSIDE the
    # observatory process, so restarting it for a deploy-verify would kill that run's engine
    # mid-flight (the orphaned-run bug). Reads EVERY lane's run lock the engine writes
    # (train_runs/.active.json = lane 1, .active.lane2.json, .active.lane3.json).
    # Only an observatory-repo run restarts the observatory; any other run has nothing to guard.
    if ! obs_repo; then
      echo "NOT YOURS — this run's repo is not the observatory's ($OBS_ROOT): its landing never"
      echo "restarts the observatory, so there is nothing to check or queue. Deploy-verify your"
      echo "project's own service only (if it has one) and leave the observatory alone."
      exit 0
    fi
    held=""
    for LOCK in "$(dirname "$DIR")/.active.json" "$(dirname "$DIR")/.active.lane2.json" "$(dirname "$DIR")/.active.lane3.json"; do
      [[ -f "$LOCK" ]] || continue
      rid="$(sed -n 's/.*"run_id": *"\([^"]*\)".*/\1/p' "$LOCK")"
      pid="$(sed -n 's/.*"pid": *\([0-9]*\).*/\1/p' "$LOCK")"
      if [[ -n "$rid" && "$rid" != "$(basename "$DIR")" ]] && kill -0 "$pid" 2>/dev/null; then
        held="$held run $rid (pid $pid, $(basename "$LOCK"));"
      fi
    done
    if [[ -n "$held" ]]; then
      echo "HOLD —$held departing/running. Do NOT restart the observatory now: it would kill"
      echo "that run's in-memory conveyor engine. QUEUE the restart instead:"
      echo "  $DIR/bin/supervisor queue-restart"
      echo "The engine restarts the observatory by itself the moment no lane is departing or"
      echo "running, and logs it in this run's log. Say so in your verdict / log."
      exit 3
    fi
    echo "SAFE — no other run is departing/running; the deploy-restart may proceed.";;
  queue-restart)
    # R1 — the restart a HOLD forbids right now is QUEUED, never skipped: the autofeed performs
    # it once no lane is departing/running (and no lane departs while it is queued — R2).
    if [[ "$ROLE" != "supervisor" ]]; then
      echo "train: queue-restart is a supervisor-only command" >&2; exit 2
    fi
    if ! obs_repo; then
      echo "train: queue-restart refused — this run's repo is not the observatory's ($OBS_ROOT);" >&2
      echo "its landing never restarts the observatory" >&2; exit 2
    fi
    Q="$(dirname "$DIR")/.restart_pending.json"
    if [[ -f "$Q" ]]; then
      echo "an observatory restart is already queued ($(sed -n 's/.*"run_id": *"\([^"]*\)".*/\1/p' "$Q")) — it serves this run too"
    else
      printf '{\n  "run_id": "%s",\n  "requested_at": "%s",\n  "requested_ts": %s\n}\n' \
        "$(basename "$DIR")" "$(ts)" "$(date +%s)" > "$Q.tmp" && mv "$Q.tmp" "$Q"
      echo "observatory restart QUEUED — the engine performs it once no lane is departing/running"
    fi
    emit "RESTART QUEUED — landing-check said HOLD; the engine restarts the observatory once no lane is departing or running.";;
  switch-coder)
    # The auditor hands the run to the SECOND CODER (CO2) — BEFORE filing the NEEDS_FIX that
    # sends the work back, so that NEEDS_FIX already reaches coder 2. Auditor-only, a reason is
    # required, refused when the run has no CO2 (no bin/coder2), and ONCE per run.
    if [[ "$ROLE" != "auditor" ]]; then
      echo "train: switch-coder is an auditor-only command" >&2; exit 2
    fi
    reason="${1:-}"
    [[ -z "$reason" ]] && { echo "usage: switch-coder \"<why coder 1 cannot finish>\"" >&2; exit 2; }
    if [[ ! -x "$DIR/bin/coder2" ]]; then
      echo "train: switch-coder refused — this run has no second coder (the card's loadout sets no CO2)" >&2; exit 2
    fi
    if switched; then
      echo "train: switch-coder refused — this run already switched to coder 2 (once per run)" >&2; exit 2
    fi
    emit "CODER SWITCH: $reason"
    echo "switched: coder 2 takes over at the next coder step — now file your verdict as usual";;
  status)
    echo "=== train run $DIR ==="; sed -n '1,40p' "$DIR/run.json" 2>/dev/null || true
    echo "--- recent log ---"; tail -n 25 "$LOG" 2>/dev/null || true;;
  *) echo "train: unknown command '$cmd' (join|log|done|verdict|blocker|blocker-real|blocker-overruled|blocker-hold|question|switch-coder|landed|landing-check|queue-restart|status)" >&2; exit 2;;
esac

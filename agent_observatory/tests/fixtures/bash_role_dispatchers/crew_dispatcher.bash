#!/usr/bin/env bash
# crew dispatcher (generated) — DO NOT EDIT. Invoked via bin/<role> wrappers.
set -euo pipefail
DIR=""; CODE=""; ROLE=""; NAME=""; WORK_ORDER=""
while [[ "${1:-}" == --* ]]; do
  case "$1" in
    --dir) DIR="$2"; shift 2;;
    --code) CODE="$2"; shift 2;;
    --role) ROLE="$2"; shift 2;;
    --name) NAME="$2"; shift 2;;
    # PLAN-FILE CONTRACT: baked ONLY into the wrapper of a role that comes AFTER the planner.
    # Its presence is what makes `status` serve the PLAN instead of the goal (see that branch).
    --work-order) WORK_ORDER="$2"; shift 2;;
    *) break;;
  esac
done
LOG="$DIR/log.md"; LOCK="$DIR/.crew.lock"
ts() { date -Iseconds; }
emit() { # $1 = full text after the colon
  ( flock 9; printf '[%s] %s (%s): %s\n' "$(ts)" "$NAME" "$ROLE" "$1" >> "$LOG" ) 9>>"$LOCK"
}
# The crew's REAL engine, read straight off crew.md's own frontmatter — never a caller-supplied
# flag. A `--engine` flag baked into the wrapper could be forged by invoking this dispatcher
# directly with a different (or no) value; crew.md is the one thing every engine itself also
# trusts (CrewRunner.run dispatches off state.engine read the same way), so a caller cannot lie
# about it without hand-editing crew.md — already forbidden, and it would desync the real engine
# too, not just this check.
crew_engine() {
  awk '
    /^---[[:space:]]*$/ { fm++; next }
    fm == 1 && /^engine:/ { sub(/^engine:[ \t]*/, ""); print; exit }
  ' "$DIR/crew.md" 2>/dev/null
}
cmd="${1:-}"; shift || true
case "$cmd" in
  join)    emit "joined, ready.";;
  log)     emit "${1:-"(no text)"}";;
  done)
    # THE WORKER HANDOFF — the worker mirror of a gate verdict. A non-gate role completes its
    # turn ONLY on this line; anything it writes with `log` is a progress note that advances
    # nothing. The `DONE:` prefix is ANCHORED at the start of the entry text, exactly like
    # `DECISION:` / `BLOCKER:`, so prose that merely mentions it never counts.
    summary="${1:-}"
    [[ -z "$summary" ]] && { echo "usage: done \"summary of what you finished\"" >&2; exit 2; }
    emit "DONE: $summary";;
  verdict)
    kind="${1:-}"; reason="${2:-}"
    case "$kind" in
      PASS|NEEDS_FIX|FAIL|REJECT) emit "DECISION: $kind — $reason";;
      *) echo "usage: verdict PASS|NEEDS_FIX|FAIL|REJECT \"reason\"" >&2; exit 2;;
    esac;;
  blocker)  emit "BLOCKER: ${1:-"(no reason)"}";;
  question) emit "QUESTION: ${1:-"(no question)"}";;
  msg)
    case "$(crew_engine)" in
      C) echo "crew: 'msg' is not available on this crew — all routing goes through the engine, no pane addresses another" >&2; exit 2;;
    esac
    to="${1:-}"; body="${2:-}"
    [[ -z "$to" ]] && { echo "usage: msg <role> \"text\"" >&2; exit 2; }
    box="$DIR/inbox/$to"; mkdir -p "$box"
    printf '%s\n' "$body" > "$box/$(date +%Y%m%dT%H%M%S)__from_${ROLE}.md"
    emit "@$to $body";;
  take)     emit "taking ${1:-} turn";;
  directive)
    case "$(crew_engine)" in
      C) echo "crew: 'directive' is not available on this crew — all routing goes through the engine, no pane addresses another" >&2; exit 2;;
    esac
    to="${1:-}"; task="${2:-}"
    [[ -z "$to" ]] && { echo "usage: directive <role> \"task\"" >&2; exit 2; }
    emit "DIRECTIVE: @$to $task";;
  status)
    echo "=== crew $DIR ==="
    if [[ -n "$WORK_ORDER" ]]; then
      # This role comes AFTER the planner: the PLAN is its goal, and the crew's ORIGINAL GOAL TEXT
      # is not fed to it (plan-file contract §3). crew.md still carries the goal — the engine needs
      # it — so print the crew's state with the goal REDACTED, and point at the plan instead.
      # The goal is a YAML block scalar: its continuation lines are indented, so the block runs from
      # `goal:` until the next line that starts in column 0. The markdown BODY below the front
      # matter repeats the goal RAW (un-indented, so it cannot be redacted line-wise) — stop at the
      # closing `---` and never print it.
      echo "work order: $WORK_ORDER"
      echo "  ^ the PLAN is your goal — read that file. The crew's original goal text is"
      echo "    deliberately not shown here: from the planner's handoff on, the plan IS the goal."
      awk '
        /^---$/ { fm++; if (fm == 2) exit; next }
        fm == 1 {
          if ($0 ~ /^goal:/) { skip = 1; next }
          if (skip && $0 ~ /^[^[:space:]]/) { skip = 0 }
          if (!skip) print
        }' "$DIR/crew.md" 2>/dev/null | sed -n '1,40p' || true
    else
      sed -n '1,40p' "$DIR/crew.md" 2>/dev/null || true
    fi
    echo "--- recent log ---"; tail -n 25 "$LOG" 2>/dev/null || true;;
  *) echo "crew: unknown command '$cmd' (join|log|done|verdict|blocker|question|msg|take|directive|status)" >&2; exit 2;;
esac

#!/bin/sh
# The observatory's antigravity binding hook — SessionStart handler.
#
# Installed as the named hook "observatory-antigravity-binding" in
# ~/.gemini/config/hooks.json by chat_history/antigravity_hook.ensure_hook_installed
# (the 2026-08-15 antigravity provider lane). agy runs it via `sh -c` once per
# conversation, at the conversation's FIRST invocation, with the SessionStart
# payload on stdin (conversationId + transcriptPath + workspacePaths + …).
#
# What it does: when the pane it runs inside names a per-pane ledger via
# AGY_HOOK_LEDGER (set at spawn by the observatory's provider plan — plain
# non-suite agy runs carry no such variable), it appends one NDJSON row
# "<epoch>\t<payload>" to that ledger. Without the variable it is a perfect
# no-op: the operator's own agy conversations are never recorded.
#
# What it must NEVER do: fail the CLI or block a turn. It always answers `{}`
# (SessionStart's stdout contract) and always exits 0.
payload=$(cat 2>/dev/null) || payload=""
if [ -n "$AGY_HOOK_LEDGER" ] && [ -n "$payload" ]; then
  dir=$(dirname "$AGY_HOOK_LEDGER")
  [ -d "$dir" ] || mkdir -p "$dir" 2>/dev/null
  printf '%s\t%s\n' "$(date +%s)" "$payload" >> "$AGY_HOOK_LEDGER" 2>/dev/null || true
fi
printf '{}\n'
exit 0

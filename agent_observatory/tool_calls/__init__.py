"""tool_calls/ — durable per-chat log of the tool invocations a CLI displayed in its terminal.

One JSONL line per call. Terminal-only (the per-CLI <cli>_tool_call_history.py extractors parse the
screen; this package only persists). Shares chat_history's identity/chat_id, dedup, and caps.
See docs/archive/HISTORY_SPLIT_PLAN.md.
"""

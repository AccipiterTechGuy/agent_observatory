"""code_history/ — durable per-chat log of the code changes a CLI displayed in its terminal.

Markdown, one section per change (filename + the diff/preview the CLI showed). Terminal-only — the
per-CLI <cli>_code_history.py extractors parse the screen; this package only persists. Shares
chat_history's identity/chat_id, dedup, and caps. See docs/archive/HISTORY_SPLIT_PLAN.md.
"""

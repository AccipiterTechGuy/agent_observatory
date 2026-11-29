# What's inside

Back to the [README](../README.md).

Two core components do the main work (the rest of the tree is in [layout.md](layout.md)):

- **`agent_observatory/`** — a FastAPI web dashboard (default `http://127.0.0.1:8131`) that
  lists running agents, mirrors their **live terminals** in an xterm.js grid, shows each
  agent's clean parsed **Conversation** (per runtime), and offers a narrow, gated write surface
  (send keys, spawn, stop, close). Read-only by default; optional hologram avatar states.
  Also hosts: one-click **spawn** of any agent runtime — eight coding-agent CLIs
  (Claude · Codex · opencode · Kimi · Qwen · Antigravity · Hermes · Grok) plus a
  local-model path, and plain bash/python/top/vim; the **Crew Deck** orchestrator (`/crew`);
  a durable **chat-history** archive (`pane_logs/chat_history/`, kept complete even for panes
  you never open); and the **LLM Lab** (`/lab`).
- **`pty_terminal/`** — the terminal layer: a long-lived **`ptyd`** daemon that owns the
  PTYs (agents survive a dashboard restart) plus an xterm.js renderer. Pure `pty.fork` +
  asyncio, no external multiplexer.

```
browser (xterm.js) ──WS──► agent_observatory :8131 ──HTTP/WS──► ptyd :8132 ──► PTY child (the agent)
```

Every page of the dashboard is shown in [screenshots.md](screenshots.md).

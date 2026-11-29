# pty_terminal

The suite's **terminal layer** — a PTY-backed terminal for AI coding agents, with **no tmux**
anywhere. It owns the slice of tmux the dashboard actually needs (spawn / persist / send / read /
resize), cross-platform-ready and quirk-free. Linux and macOS use stdlib `pty.fork()`
plus asyncio; native Windows has a kernel32 ConPTY implementation and a
reader-thread bridge for ProactorEventLoop, but its acceptance lane is held
pending hosted verification. Native Windows `ptyd` is not currently claimed;
WSL2 is the supported Windows terminal path.

In **`agent_observatory`** this provides the long-lived **`ptyd`** daemon that
`agent_observatory` drives — it holds the agent PTYs in a separate process, so the agents survive
a dashboard restart. The suite starts it on **`127.0.0.1:8132`**:

```bash
# from the suite root — start_suite.sh runs this for you
./restart_ptyd.sh                  # ptyd on 127.0.0.1:8132 (PTYD_PORT overridable)
```

The standalone web renderer (`webapp/` + `start_web.sh`) is **not** used in the suite — the
observatory is the web front-end — but still works on its own for isolated testing (ptyd `:8122`,
web `:8121`):

```bash
./start_ptyd.sh                    # session daemon (owns the PTYs)   127.0.0.1:8122
./start_web.sh                     # standalone xterm.js renderer     127.0.0.1:8121
./teardown.sh                      # stop web + ptyd + all child PTYs
./run_tests.sh                     # unit + E2E
```

## Why it replaces tmux

| tmux job | how pty_terminal does it |
|---|---|
| spawn a CLI | `pty.fork()` + exec (`ptyd/session.py`) |
| persist across disconnect/restart | the **ptyd daemon** owns the PTYs in a separate process |
| multiplex N sessions | daemon tracks many; the UI lists them (no split layouts) |
| send-keys | write bytes to the PTY master (WS binary frames) |
| capture-pane / scrollback | ring buffer + xterm.js scrollback — full fidelity, no alt-screen loss |
| resize-window | `TIOCSWINSZ` from xterm's fit addon |

## Architecture

```
browser (xterm.js) ──WS──► agent_observatory :8131 ──HTTP/WS──► ptyd :8132 ──► PTY child (the agent)
```

- `ptyd/` — the daemon: `session.py` (one PTY + agent-kind inference), `manager.py` (caps/prune),
  `daemon.py` (HTTP/WS API the observatory's `ptyd_client` speaks to). The POSIX syscall
  backend is in `ptyd/platform/posix/`; the held, unverified native Windows ConPTY,
  pipe I/O, and descendant Job Object implementation are in `ptyd/platform/windows/`.
- `webapp/server.py` — the standalone thin proxy + static host (legacy; unused under the suite).
- `static/` — `index.html` + `app.js` + vendored `xterm.js` for the standalone renderer.

## Safety

- Loopback only (`127.0.0.1`). The WS lets the browser run commands in a real PTY — an **RCE
  surface if ever exposed**. Keep it on loopback (or behind your own authenticated proxy).
- Hard caps: `PTYD_MAX_SESSIONS` (default 32 in the suite), a bounded ring per session, bounded
  subscriber queues, zombie reaping, optional idle-kill. A spawn flood holds the cap with flat RSS.
- Test real agents only in `sandbox/`; never spawn in a real workspace.

## Troubleshooting

**ptyd pinned at ~100% CPU / terminals stutter** — orphaned subscriber queues. Signature:
`GET /sessions` reports many more `subscribers` than there are live sockets. Clear them live,
**without a restart (agents stay up)** — point at the suite's ptyd port (`:8132`, or `:8122`
standalone):

```bash
curl -s -X POST http://127.0.0.1:8132/sessions/<sid>/gc_subscribers   # {before,dropped,after}
```

Suite restart note: `restart_ptyd.sh` is start-if-not-running — a real restart is `stop_suite.sh`
then `start_suite.sh`, **and that kills the live agents**. The `gc_subscribers` endpoint is the
no-restart alternative.

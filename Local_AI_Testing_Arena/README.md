# Local AI Testing Arena

> **Linux only.** The jail is built with bubblewrap and Linux namespaces, which macOS and native
> Windows do not have. There the Crew Deck's `local` runtime cannot start, and it is never run
> unjailed instead. The hosted runtimes (Claude, Codex and the rest) do not use this arena and
> work on every platform. WSL2 is a real Linux kernel and is expected to work, but is untested.

The **locked, isolated sandbox** for autonomous AI agents (wavefront crew soldiers). Build happens HERE,
breaks stay HERE.

## How the jail works
Agents are confined with **bubblewrap**. A per-run subdir under `runs/` is bind-mounted as the agent's
root **`/workspace`**, and *nothing else* from `/home` or the repo is mounted. Inside the jail the agent
sees only:

- `/workspace` — its arena (the only writable place)
- read-only `/usr /bin /lib` — python + coreutils, so it can actually code
- `/tmp` — a tmpfs

**There are NO `/home/...` references and no path up to the repo.** `cd ..` from `/workspace` hits the
jail root, not the real parent — so a soldier cannot reach `agent_observatory/restart_observatory.sh` or
anything else outside the arena. A rogue `rm -rf` / runaway script only affects this disposable folder.

## What agents get (they can code)
`python3` + venv `pip`, `pytest`, `git` (local only), and coreutils (`ls cat grep find mkdir cp mv sed awk`).
Security comes from the **jail**, not a command list — `python` can do anything, so the boundary is the
sandbox: throwaway dir + no `/home` + no network egress (except the model) + unprivileged + cgroup caps.

## Layout
- `runs/<crew-or-run-id>/` — one disposable scratch dir per agent/crew run (gitignored).

> Wired via `CREW_RUNTIME_POLICY[runtime]["sandbox"]` (`agent_observatory/crew/arena.py`,
> `bwrap_argv`/`wavefront_jail_env`); the crew `local` runtime spawns wavefront jailed here; the Crew Deck's
> "Local-agent box" field picks the run folder.

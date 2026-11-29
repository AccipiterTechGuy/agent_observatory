# After installing

Back to the [README](../README.md).
Install guides: [Linux](install-linux.md) · [macOS](install-macos.md) · [Windows (WSL2)](install-windows-wsl.md).

## Day-to-day (after first setup)

```bash
cd agent_observatory
./start_suite.sh          # start
# open http://127.0.0.1:8131
./stop_suite.sh           # stop
```

## Optional next steps

| Want… | Do… |
|-------|-----|
| Voice, after a `--tier core` install | `./stop_suite.sh` then `./setup.sh --tier voice --tier voice-in`, then `./start_suite.sh` (HoloChat's mic buttons need both) |
| Everything enabled in config | `./install.sh` with no `--tier` (heavier; voice defaults on) |
| Coding agents in the UI | `python3 suitectl.py agents` shows which of the eight CLIs this machine has; `--agents all` (or `ask`, or `claude,codex`) installs the missing ones. Recipes and sources: [`agent-cli-install.md`](agent-cli-install.md). Auth stays yours — the step prints the login command per CLI. Not required for bash/python panes. |
| Check health | `python3 suitectl.py doctor` |
| Codex panes close right after opening | Codex's shared background service is stuck (`failed to load workspace requirements`). The dashboard now restarts it once automatically; by hand: `codex app-server daemon restart`. `suitectl doctor` also warns when the Codex CLI and that service differ in version (`codex update`). |
| Crew Train on a new machine or account | First sign in each agent CLI you will use (e.g. `claude auth login`, `codex login`), then open **Settings → Crew Train defaults → Agent calibration** and press **Calibrate** for each one. The Train's model/effort pickers read `agent_observatory/train/agent_config.json`, which ships calibrated from another machine's accounts — and which models a CLI offers depends on your account. Calibration refuses (stores nothing) while a CLI still shows a login screen. It rewrites that tracked file; committing the refreshed catalog is fine (it becomes the shared one). Not needed for Crew Deck crews (`/crew`, `crewctl`): they do not read the catalog. |

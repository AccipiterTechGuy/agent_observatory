# Agent Observatory

**Build your own AI coding team. Give it a queue of work, from the first implementation to the final push.**

The part of coding I wanted help with wasn’t just writing code. It was everything I kept doing
between prompts: reading the diff, spotting what the coder missed, asking for a fix, and
checking it all over again. I built Agent Observatory so an AI team could take on that work.

## How your AI team works

You choose the agents, give each one a role, and write their prompts. The workflow engines
coordinate the handoffs. A coder implements the task. A separate auditor reviews the changes
and sends problems back for rework. A verifier checks the result against your brief. When your
workflow calls for it, the team can commit and push the finished work.

## From one idea to weeks of queued work

Start with a single feature and see how your team handles a real task in your repository. Try a
different auditor, refine a prompt, or change what counts as done. Once you trust the setup,
you can break a larger project into tasks and queue up weeks’ worth of work. The team can move
from one task to the next while you’re away from the keyboard. You can watch the terminals live
or step in when a decision needs you.

## Why I released it

Agent Observatory started as a hobby experiment. I built it for fun because I wanted to see
what would happen if the coding agents I already used could work together. When I saw them
catch each other’s mistakes and carry real tasks through to completion, I decided to release it
so anyone could build a team of their own.

## Inside the Observatory

Agent Observatory runs the coding-agent CLIs you already use (Claude Code, Codex and six more)
in live terminals that you can watch and type into at any moment. Every agent is its maker's
own CLI, signed in with your own account: nothing is imitated. The Observatory starts the
agents, shows them side by side and lets them work together in crews, where one agent
writes the code and others check it.

Under the hood it is a FastAPI dashboard over a long-lived PTY backend, all loopback-only:
restart the dashboard without killing the agents.

> **Capacity, tested on one machine (Threadripper 3960X, 251 GB RAM):**
> - **25** agents working at once with a responsive dashboard
> - **96** agent terminals by default
> - **200** agents given the same prompt at once, and all finished
>
> Above 25 the dashboard may slow down, but agents keep running.

<p align="center">
  <a href="https://buymeacoffee.com/art_tech_guy">
    <img src=".github/buy_me_a_coffee.jpeg" alt="Buy Me a Coffee — support · inspire · create" width="640">
  </a>
</p>

<p align="center">
  If this project saves you time, you can
  <a href="https://buymeacoffee.com/art_tech_guy"><b>buy me a coffee</b></a>.
</p>

<p align="center">
  <img src="docs/screenshots/obs-crew-train.webp" alt="Agent Observatory Crew Train board" width="880">
</p>

| Platform | State |
|---|---|
| Linux (Ubuntu / Debian 24.04+) | ✅ works, verified end to end |
| macOS | ✅ works, verified on an Intel Mac |
| Windows | ⬜ not tested: WSL2 may work ([guide](docs/install-windows-wsl.md)) · native Windows not supported |

Once installed, the dashboard is at `http://127.0.0.1:8131`. Everything binds to `127.0.0.1`
only; read [SECURITY.md](SECURITY.md) before you expose anything.

## Quick start

First install the system packages and Python for your platform: follow the guide for
[Linux](docs/install-linux.md), [macOS](docs/install-macos.md) or
[Windows (WSL2), not tested](docs/install-windows-wsl.md). Then:

```bash
git clone https://github.com/AccipiterTechGuy/agent_observatory.git
cd agent_observatory
./install.sh        # once, and after upgrades
./start_suite.sh    # then open http://127.0.0.1:8131
```

Stop it with `./stop_suite.sh`. Sign in to each coding-agent CLI you want to use;
`python3 suitectl.py agents` shows which of the eight this machine has. Day-to-day use and
common fixes are in [After installing](docs/after-install.md).

## What you can do

### Watch and drive agents

Spawn any of eight coding-agent CLIs (Claude Code, Codex, opencode, Qwen, Antigravity, Kimi,
Hermes and Grok) or a model on your own machine, each in a live terminal you can read and type
into, and read each agent's conversation as clean text on the Live Sessions page. Agents keep
running when you restart the dashboard, and finished sessions stay readable under Closed Sessions.
More: [What's inside](docs/features.md).

### Crew Deck: a team for one goal (`/crew`)

Pick a crew, give it a goal and a project, and each agent works one role in its own
terminal: planner, coder, polisher, tester, auditor, supervisor, integrator or documenter, or
researchers and a synthesizer for a research crew. Seat the agents by hand (click an agent,
then a role, and spawn more with the + buttons at the top of the page), or let your coding
agent do the whole setup with the `crew-deck` skill. Every check files a verdict, and anything
short of a pass goes back to the coder. The crew works on its own branch in a separate git
worktree (or in a sandbox when you name no project) rather than in your working copy; S6 also
merges the result into the branch your goal names. Crew agents start with their CLI's
auto-approve flags, where the CLI has one, so they can work unattended, and you can type into
any agent's terminal to steer. Presets S1–S7 build code; R8 and R9 research a topic.
More: [Crew Deck reference](agent_observatory/docs/architecture/crew.md).

### Crew Train: a queue that runs itself (`/train`)

Write jobs as cards on a board, pick the agent, model and effort for each seat, and put a card
on the rails. A coder builds it on its own branch, an auditor tries to break it and a
supervisor verifies it; anything short of a pass goes back for rework without a click. Up to
three lanes run side by side. Autofeed (off by default) departs the next card when a lane is
free, and a pass can merge and push for you if you switch that on. When the crew needs a
decision only you can make, the run holds with its question (up to 24 hours by default) until
you rule on it, and a stopped run can resume where it ended. Like crew agents, the seats start
with their CLI's auto-approve flags.

**Start cheap, finish strong.** Give a card a backup coder and a model on your own machine can
do the coding first, for example Hermes on a local Qwen or DeepSeek model. If the auditor or
the supervisor sends the work back more than twice (set one to five, for the board or per
card), the backup coder, for example Claude or Codex, takes over by itself in the same worktree
and branch; the auditor or you can call the switch sooner. A card the local model finishes
never needs the backup, so the more cards it finishes, the more of the coding runs on your own
hardware. Keep the backup on a different model from the auditor, so the check stays independent.

### Your standards, in every prompt

What each role is told is yours to edit. Crew Deck has a prompt box for every role of every
preset, research crews included, and Crew Train has one each for the coder, the auditor and
the supervisor. Write in your own quality bar, such as the tests to run, the sources to trust
or what counts as done, and crews you start later are briefed with it, unless you give one
crew its own brief for that role. An empty box means the built-in default, and the engine adds
its own rules to every brief, so editing a box cannot remove them.

### Let your coding agent drive it

Two agent skills, `crew-deck` and `crew-train`, let Claude Code, Codex or another agent that
can read a skill file and run commands drive the Observatory for you from one chat. It turns
your directions into a goal or a card, shows you the crew before anything starts, launches it
when you say go, follows it and reports back. Install them from [skills/](skills/README.md).

### HologramChat and the LLM Lab

Talk to an agent and a local model through animated 3D character heads in HologramChat, and
run models on your own hardware in the LLM Lab (`/lab`).

### Space Hub (separate, paid)

Space Hub is a paid add-on that runs several coders on one brief at once, in parallel
branches, with twelve formations on a visual HUD. It installs into its own `space_hub/` folder
and shows up as the Space Hub tab; the Observatory works fully without it. It is sold
separately and is not part of this GPL program.
More: [The Space Hub tab](agent_observatory/docs/architecture/space_hub_tab.md).

## Guides

- **[Install on Linux](docs/install-linux.md)**: step by step for Ubuntu / Debian
- **[Install on macOS](docs/install-macos.md)**: step by step for Macs
- **[Install on Windows (WSL2)](docs/install-windows-wsl.md)**: not tested; WSL2 may work
- **[After installing](docs/after-install.md)**: day-to-day use, voice, coding agents, common fixes
- **[Coding agent CLIs](docs/agent-cli-install.md)**: install Claude, Codex and the other agents
- **[Agent skills](skills/README.md)**: let Claude Code or Codex run crews and the Crew Train
- **[What's inside](docs/features.md)**: the dashboard and the terminal daemon
- **[Screenshots](docs/screenshots.md)**: every page of the dashboard
- **[Platform support](docs/platform-support.md)**: systems, install tiers and Python versions
- **[Configuration](docs/configuration.md)**: `suitectl`, local settings and ports
- **[Security](SECURITY.md)**: the loopback rule and what it protects against
- **[Running the tests](docs/testing.md)**: the test gates and how to run them
- **[Repository layout](docs/layout.md)**: what lives where, and every dashboard page
- **[Full documentation](agent_observatory/docs/INDEX.md)**: the deep docs

## Tour

| | |
|---|---|
| <img src="docs/screenshots/obs-terminal-1.png" alt="Terminal Page: Claude, Codex, opencode and Qwen terminals side by side" width="420"><br>**Terminal Page**: watch agents work in real time | <img src="docs/screenshots/obs-hologramchat.webp" alt="HologramChat Station" width="420"><br>**HologramChat**: talk to an agent and a local model |
| <img src="docs/screenshots/obs-crew.webp" alt="Crew Deck: a Full Pipeline crew, each role seated with a different agent" width="420"><br>**Crew Deck**: seat an agent in every role | <img src="docs/screenshots/obs-llm-lab.webp" alt="Local LLM Lab" width="420"><br>**LLM Lab**: run models on your own hardware |
| <img src="docs/screenshots/obs-research.webp" alt="Research" width="420"><br>**Research**: reference material for agents | <img src="docs/screenshots/obs-closed-sessions.webp" alt="Closed Sessions" width="420"><br>**Closed Sessions**: history of finished work |
| <img src="docs/screenshots/obs-cli-gallery.webp" alt="CLI Gallery" width="420"><br>**CLI Gallery**: the animated agent robots | <img src="docs/screenshots/obs-hgc-gallery.webp" alt="HGC Gallery" width="420"><br>**HGC Gallery**: the HologramChat heads |

More, full size: [docs/screenshots.md](docs/screenshots.md).

## License

The source code is licensed under the **GNU General Public License, version 3 only**
([LICENSE](LICENSE), `SPDX-License-Identifier: GPL-3.0-only`). The project names, logos and
the robot and head artwork are reserved: forks may ship them unmodified, see
[ASSETS_LICENSE.md](ASSETS_LICENSE.md). Third-party components and their licences are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Copyright (C) 2026 AccipiterTechGuy

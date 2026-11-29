# Install Agent Observatory on Linux

Back to the [README](../README.md). On a Mac? See [Install on macOS](install-macos.md).
On Windows? See [Windows (WSL2)](install-windows-wsl.md).

Ubuntu / Debian 24.04+ is recommended and verified. Do these steps **in order**. You only
need this once per machine, then day-to-day is start / stop / open the browser.

## 1. Install system packages (once)

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip python3-psutil git \
  bubblewrap curl ca-certificates
```

Needs **Python ≥ 3.11**. Works on **3.14**, so a stock Ubuntu 26.04 (whose default `python3` is
3.14) is fine. No compilers or `-dev` headers are needed: every pinned dependency installs from
a wheel.

See [Platform support](platform-support.md) for the one tier that is still 3.13-only.

## 2. Get the code

```bash
git clone https://github.com/AccipiterTechGuy/agent_observatory.git
cd agent_observatory
```

SSH works too: `git clone git@github.com:AccipiterTechGuy/agent_observatory.git`.
There is no `curl … | bash` one-liner, on purpose: clone first, so you can read `install.sh`
before you run it.

## 3. Build the suite (once, or after upgrades)

```bash
./install.sh
```

That installs the **dashboard + terminal daemon + voice + LLM Lab proxy** (`core` + `voice` +
`voice-in` + `lab`): the HoloChat **Hold to talk** / **Voice channel** buttons need both voice
tiers, and stay greyed out without them. `./install.sh --tier core` is the lighter
dashboard-only build; add voice later from [Optional next steps](after-install.md#optional-next-steps).
Use **either** `./install.sh` **or** `./setup.sh` — not both for the same step.
`install.sh` is preferred: it stops any running services, then builds the venvs.
(`./setup.sh` does the same build if you are already inside the repo and services are stopped.)

## 4. Start

```bash
./start_suite.sh
python3 suitectl.py status     # ptyd, observatory, vtt and sidecar should all say "running"
```

## 5. Open the dashboard

In your browser:

```text
http://127.0.0.1:8131
```

LLM Lab: `http://127.0.0.1:8131/lab`

## 6. Stop (when you are done)

```bash
./stop_suite.sh
```

Next: [After installing](after-install.md) — day-to-day use, voice, coding agents and fixes for
common problems.

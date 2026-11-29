# Install Agent Observatory on macOS

Back to the [README](../README.md). On Linux? See [Install on Linux](install-linux.md).

Verified on one Intel Mac (Sonoma 14.8, Python 3.13). Do these steps **in order**. You only
need this once per machine, then day-to-day is start / stop / open the browser.

**Not available on macOS:** the Crew Deck's `local` agent, which runs jailed in
`Local_AI_Testing_Arena/` and needs Linux bubblewrap (Claude, Codex and the other hosted
runtimes are not jailed and work on Macs); Linux desktop launchers; and the Nemotron speech
engine (it needs Linux + an NVIDIA GPU; the default Parakeet speech recognition works on Macs).

## 1. Install the prerequisites (once)

Do not replace `/usr/bin/python3`, disable SIP, or change macOS itself.

1. Install Apple's Command Line Tools — they provide Git and the Swift compiler that builds the
   native HologramChat app:

   ```bash
   xcode-select --install
   ```

2. Install Python **3.13** with [Astral uv](https://docs.astral.sh/uv/getting-started/installation/).
   Apple's own Python is 3.9 (too old), and Intel Macs cannot use 3.14 for the voice tiers
   (ONNX Runtime's last Intel macOS wheel, 1.23.2, stops at 3.13):

   ```bash
   curl -fLsS https://astral.sh/uv/install.sh -o /tmp/observatory-install-uv.sh
   sh /tmp/observatory-install-uv.sh
   export PATH="$HOME/.local/bin:$PATH"
   uv python install 3.13 --default
   python3 --version
   ```

   It must print **3.13.x**. If it prints another version, another Python is earlier on your
   `PATH`; run the `export` line again in this terminal and continue here. (After the first
   install the suite remembers its own Python in `.suite-controller/`, so later terminals do
   not matter.) Never use `pip --break-system-packages`.

3. Check that Python can reach PyPI over TLS:

   ```bash
   python3 -c 'import ssl, venv, urllib.request; print(urllib.request.urlopen("https://pypi.org/simple/", timeout=15).status)'
   ```

   Expect **200**. Never disable certificate verification to get past an error.

4. **Intel Macs only, for the `lab` tier (the LiteLLM proxy):** its security pin,
   `cryptography==50.0.0`, publishes no Intel macOS wheel, so pip builds it from source, which
   needs an OpenSSL 3 (pip fetches Rust by itself). Install one — e.g. `brew install openssl@3`
   once [Homebrew](https://brew.sh) is installed — and run step 3 below as
   `OPENSSL_DIR="$(brew --prefix openssl@3)" ./install.sh`. Without it the installer warns, the
   `lab` tier fails and is rolled back, and everything else installs normally. Apple silicon is
   not affected.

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
tiers, and stay greyed out without them. On macOS it then builds **HologramChat.app** into
`~/Applications` from this checkout — compiled locally and ad-hoc signed, not an
Apple-notarized download (`--no-desktop-app` skips it; `agent_observatory/bin/heads install`
rebuilds just the app). The first build takes several minutes. `./install.sh --tier core` is
the lighter dashboard-only build; add voice later from
[Optional next steps](after-install.md#optional-next-steps).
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

macOS desktop app: open **HologramChat** from `~/Applications` (or the dashboard's HologramChat
tab). The first Talk / voice-channel press asks for microphone permission; push-to-talk from
anywhere is **Control–Option–P** (switchable in its Settings).

## 6. Stop (when you are done)

```bash
./stop_suite.sh
```

Next: [After installing](after-install.md) — day-to-day use, voice, coding agents and fixes for
common problems.

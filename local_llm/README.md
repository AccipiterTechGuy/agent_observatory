# local_llm — the local-model proxy stack

Lets the **`claude` CLI run on a LOCAL model** (the HoloChat `+ Gemma (local)`
button). `claude` speaks the Anthropic Messages API; `llama-server` speaks the
OpenAI API — so a **LiteLLM proxy** bridges them:

```
claude  ──ANTHROPIC_BASE_URL=:4000──►  LiteLLM (:4000)  ──►  llama-server (:8090)  ──►  local model
```

> The **LLM Lab** (`/lab`) does **not** use this — it talks to `llama-server`
> directly. This stack is only for the claude-on-local path.

## Files
- `litellm_local.yaml` — LiteLLM config: maps a model name → the llama.cpp `:8090` backend.
- `requirements.txt` — `litellm[proxy]` (built into `../.proxy-venv`, gitignored).
- `start_local_llm.sh` — builds `.proxy-venv` if missing, then starts the proxy on `:4000`.

## Heads-up: this tier installs one proprietary package

`litellm` itself is MIT, but the **`[proxy]` extra** — which this tier needs, because
`start_local_llm.sh` runs the `litellm` proxy server — hard-requires **`litellm-enterprise`**
(`==0.1.62` for litellm 1.100.4; it was `==0.1.42` for 1.88.0). That package declares
`License-Expression: LicenseRef-Proprietary`, and its licence says:

> This software … may only be used **in production**, if you … have agreed to … the BerriAI
> Subscription Terms of Service … Notwithstanding the foregoing, you may copy and modify the
> Software **for development and testing purposes, without requiring a subscription**. … it is
> **forbidden to copy, merge, publish, distribute, sublicense, and/or sell** the Software.

What that means here:

- **Nothing is violated by installing it.** Your own `pip` fetches it from PyPI; this repository
  neither ships nor redistributes it.
- **It cannot be bundled.** Any container image, installer or export that includes a built
  `.proxy-venv` would be redistributing it, which the licence forbids outright.
- **"Production" use implies a BerriAI subscription.** Development and testing are explicitly
  free. Where the line falls for day-to-day personal use is upstream's ambiguity, not ours.
- Plain `litellm` (no `[proxy]`) does **not** pull it — but then there is no proxy server, which
  is the whole point of this tier.

This tier is optional and explicit (`--tier lab`); nothing else in the suite installs it. See
[`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) §2.

## Use — one command
```bash
# 1. load a model in the LLM Lab (/lab → Start), then:
./local_llm/claude_local.sh             # runs `claude` on whatever model the Lab has loaded
./local_llm/claude_local.sh -p "hi"     # one-shot; any claude args pass through
```
`claude_local.sh` reads the loaded model from the lab server (:8090), makes sure the
LiteLLM proxy is up (starts it if not), and launches the **real Claude Code harness**
driven by that local model. The proxy is a **wildcard passthrough**, so it works for
*any* loaded model — no per-model config.

Other entry points to the same thing:
- the **`+ Gemma (local)`** button on the HoloChat (`/talk`) page (spawns it as a pane), or
- manually: `ANTHROPIC_BASE_URL=http://localhost:4000 ANTHROPIC_AUTH_TOKEN=local ANTHROPIC_MODEL=<loaded-model-id> claude`

Start just the proxy: `./local_llm/start_local_llm.sh`. Stop it: `fuser -k 4000/tcp`.

## Prereqs
- A running `llama-server` on `:8090` (start one via the Lab, or `agent_observatory/llm_lab/`).
- The `claude` CLI on `PATH` (only for the claude-on-local path).

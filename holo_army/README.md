# Holo Army

A clean-provenance, **local-LLM** coding-agent harness. A single-agent "soldier" (package `holo_army.wavefront`, command `wavefront`)
drives a local model on an OpenAI-compatible endpoint (llama.cpp `llama-server`, default
`http://127.0.0.1:8090/v1`) and runs as a pane inside the agent observatory. Soldiers swarm into a
crew — "Holo Army goes live."

- **No Anthropic code / API / CLI**, no `claude` binary, no "Claude" branding. Talks only to the
  local endpoint.

## Status
Phase 0 is built: the model client and caps probe (`wavefront/model/`), the agent loop with
reflection and transcript, the tool registry with its dual TEXT/JSON parser, the core tools, the
SEARCH/REPLACE edit engine, the exec gate and the TUI. Each step has its test in
`tests/test_ha_0_*.py`.

## Dev
```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/wavefront               # a soldier on the local model (or: python -m holo_army.wavefront)
.venv/bin/python -m pytest         # HA-T-* tests (need llama-server on :8090)
```

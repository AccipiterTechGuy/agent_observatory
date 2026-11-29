# LLM Lab

> **Note:** written for an earlier port layout. Where this page names `80xx` ports, today's are
> observatory **:8131**, ptyd **:8132**, standalone web **:8121** / ptyd **:8122**, VTT **:8177**,
> STT sidecar **:8178**.

A self-contained model **control plane** for the agent observatory: pick a local
GGUF model, **start / stop / switch** its `llama-server`, edit per-model settings,
and **chat** with it (streaming, with optional thinking). Mounted at **`/lab`** and
linked from the **Terminal page** (`/live_pty`).

It is a sibling package of `observatory/` (like `crew/`) — deliberately **outside**
the read-only AST self-check, because it spawns a subprocess (`llama-server`) and
writes transcripts. `app.py` only mounts it (`include_router(lab_router)`).

There is **no coupling to any other project, job runner or systemd unit** — server lifecycle is a
tracked `subprocess.Popen`, gated only on **free VRAM + a free port**.

---

## Dependencies

### 1. Python — already covered by the observatory venv
The Lab imports only `fastapi`, `httpx`, and `pyyaml` (+ stdlib). All three are in
[`agent_observatory/requirements.txt`](../requirements.txt), so **`./setup.sh` (which
builds `agent_observatory/.venv`) installs everything the Lab needs to run.** No extra
`pip install` is required for the Lab itself.

| Package | Used for |
|---|---|
| `fastapi` / `starlette` | the `lab_router` routes |
| `httpx` | streaming chat proxy → `llama-server` |
| `pyyaml` | reading/writing the model registry |
| `uvicorn` | (serves the whole observatory) |

### 2. External prerequisites — required to actually run a model
These are **not** pip-installable; the Lab calls out to them. Paths are configured in
`config/llm_lab_config.yaml` and the per-model
`config/llm_lab_registry.yaml`.

| Prereq | Default / where | Notes |
|---|---|---|
| **`llama-server`** (llama.cpp, CUDA build) | `config/llm_lab_config.yaml → server.bin`<br>(default `llama-server` on `$PATH`) | Build llama.cpp with CUDA. The Lab `Popen`s this per model. Set an absolute path in your (gitignored) `llm_lab_config.yaml` if it's not on `$PATH`. |
| **`vllm`** (optional, Linux + NVIDIA) | `config/llm_lab_config.yaml → server.vllm_bin`<br>(default `vllm` on `$PATH`) | Only for registry rows with `engine: vllm`. Point it at the `vllm` CLI of a venv that has vLLM (e.g. the local router's `engines/vllm/.venv/bin/vllm`). See **Engines** below. |
| **`nvidia-smi`** on `PATH` | system | Used for the free-VRAM gate before Start. Without it, Start refuses. |
| **GGUF model files** | `llm_lab/models/*.gguf` (default, gitignored) — or any disk | Each `path:` in your `llm_lab_registry.yaml` (copy from `llm_lab_registry.example.yaml`). Point at `llm_lab/models/` or any location you like. |
| **GPU** | single CUDA device | One model loads at a time; Start/Switch is VRAM-gated (`vram_mib` + `vram_headroom_mib`). |

> A model row in the registry won't be startable if its `path:` doesn't exist on disk —
> `GET /api/lab/models` reports `path_ok` per row. Download/convert the GGUF, drop it in
> the models dir, and (if new) add a registry row.

### 3. Optional — only for the HoloChat "local claude" path (NOT the Lab)
The Lab talks to `llama-server` **directly** and needs none of this. The HoloChat
`+ Gemma (local)` button (claude harness on a local model) additionally needs:

| Prereq | Where |
|---|---|
| **LiteLLM proxy** | [`../../local_llm/`](../../local_llm/) (`.proxy-venv`, `litellm_local.yaml`) — Anthropic→OpenAI shim |
| **`claude` CLI** | on `PATH` |

See [`local_llm/README.md`](../../local_llm/README.md).

---

## Memory placement — fitting big models (MoE expert offload)

> **The fundamental rule:** the **GPU is the fast tier — anything you can keep there
> must stay there. CPU/RAM is the overflow bucket, used only when the GPU genuinely
> can't fit.** (Measured guidance for Qwen3.6-35B-A3B on a 24 GB RTX 3090, from a 30-phase
> tuning sweep.)

A big **Mixture-of-Experts** model (e.g. Qwen3.6-**35B**-A3B, ~20.6 GB of Q4 weights)
won't fit purely on a 24 GB GPU once anything else uses VRAM. The control is
**`--n-cpu-moe N`** — move the **first N layers' expert FFN weights to CPU RAM**
(~**0.46 GB/layer**). The Lab passes this from each model's **`recommended_n_cpu_moe`**
(editable in the **Model spec** panel; `0` = everything on GPU).

**`ncpu` sets the speed/VRAM tier — not `ctx`** (this hybrid arch has a tiny KV cache,
so even 256K context fits):

| `recommended_n_cpu_moe` | Decode | VRAM used | When to use |
|---|---|---|---|
| **0** (all on GPU) | **~136 tps** | ~23.4 GB | LLM-only, max speed — *only if the GPU is otherwise free* |
| **8** (light offload) | **~72 tps** | ~19.7 GB | **default here** — fits alongside the ~1.8 GB voice model |
| **16** (heavy offload) | **~50 tps** | ~17.8 GB | maximum headroom (e.g. LLM + a game) |

**How to tune** (Model spec panel → `recommended_n_cpu_moe`, then Start/Switch):
1. Start at the **lowest `ncpu` that fits** — that's the fastest.
2. If Start refuses on VRAM (or it OOMs at load), **raise `ncpu`** (more layers → CPU → less VRAM, a bit slower).
3. If you free other VRAM (e.g. stop the voice model), **lower `ncpu` toward 0** for full speed.

`vram_mib` in the registry is just the **guard threshold** — set it near the tier's
real "VRAM used" so Start admits the model when there's enough free. KV-cache quant
(`recommended_kv_quant`, `q8_0` daily / `q4_0` for huge context) changes *fit*, not speed.

> Caveat: the cook's `llama.cpp` carries a local `qwen35moe.cpp` rope patch
> (rule 46 §3) — it does **not** survive a fresh `git clone` of llama.cpp. The Lab
> uses the same binary, so a re-cloned/rebuilt llama.cpp may need that patch re-applied
> to load Qwen3.6 GGUFs.

---

## Engines — llama.cpp or vLLM, per registry row

Each registry row names its engine with `engine:` — `llamacpp` (the default, and every row
written before vLLM) or `vllm`. Both serve the same OpenAI API on the Lab port, and a vLLM
server is named after the row's `id`, so the Lab chat, wavefront and the claude harness need
no change when a row switches engine.

| | llama.cpp (`llama-server`) | vLLM (`vllm serve`) |
|---|---|---|
| Model | one `.gguf` file (`path:`) | a Hugging Face model directory (`path:` = the snapshot dir) |
| Platforms | Linux, macOS (Metal), Windows | Linux + NVIDIA only |
| Strength | one chat, long contexts, MoE experts in RAM (`--n-cpu-moe`) | many parallel requests (continuous batching) |
| Start | seconds | minutes (compile + CUDA graphs) — `server.vllm_start_ready_timeout_seconds` |

Measured 2026-10-26 on an RTX 3090 (Qwen3.8-27B 4-bit both sides, 3K-token agent briefing,
400 tokens out): total tok/s at 1/2/4/8 parallel agents — llama.cpp 41/70/92/107, vLLM
47/85/160/163. vLLM's limit on a 24 GB card is room: ~17 GB of weights left 21K tokens of KV
cache in total (16K context per request). Moving weights to RAM (`--cpu-offload-gb`) bought
4x the room but cut each agent to ~5 tok/s — don't.

vLLM row keys: `gpu_memory_utilization` (0.90), `max_num_seqs` (8), `recommended_ctx` (the
`--max-model-len`), `tool_call_parser` (Qwen3.5+ write `<function=…>` XML: `qwen3_coder`),
`reasoning_parser` (`qwen3`), `extra_args` (card workarounds — on a 3090 with CUDA < 12.8 a
checkpoint that declares an fp8 KV cache needs `--kv-cache-dtype bfloat16 --attention-backend
FLASH_ATTN`), optional `start_timeout_s`.

## Config knobs (`config/llm_lab_config.yaml`)

- `server.bin` — path to the `llama-server` binary.
- `server.vllm_bin` — path to the `vllm` CLI (rows with `engine: vllm`); its venv's `bin/` is put
  first on the child's PATH.
- `server.vllm_env` — extra environment for the vLLM child (e.g. `HF_HOME`), on top of the engine
  defaults (no telemetry, offline Hugging Face cache, vLLM's own sampler).
- `server.vllm_start_ready_timeout_seconds` — wait for a vLLM start (900).
- `server.port` — lab server port (default **8090**).
- `server.start_ready_timeout_seconds` — wait for `/v1/models` after launch (120).
- `server.vram_headroom_mib` — extra free VRAM required over a model's `vram_mib` (512).
- `server.start_min_vram_free_mib` — fallback VRAM floor when a row omits `vram_mib`.
- `chat.*` — default temperature / top_p / max_tokens / system prompt.

Per-model runtime (context size, kv quant, vram_mib, etc.) lives in
`llm_lab_registry.yaml` and **wins** over the fallbacks above when that model starts.
The **Model spec** panel in the UI edits these registry rows.

---

## API (mounted by `app.py`)

| Method | Route | Purpose |
|---|---|---|
| GET | `/lab` | the page |
| GET | `/lab/assets/{path}` | page JS/CSS (path-contained) |
| GET | `/api/lab/models` | registry models + `path_ok` |
| GET | `/api/lab/status` | running/ready/active model/port/VRAM |
| POST | `/api/lab/start` | start a model's server (VRAM-gated) |
| POST | `/api/lab/stop` | stop the running server |
| POST | `/api/lab/switch` | stop current + start another |
| GET/POST | `/api/lab/settings` | read/persist a registry row (`{model_id, fields}`) |
| POST | `/api/lab/chat` | SSE streaming chat (with `enable_thinking`) |
| POST | `/api/lab/chat/agent` | **501** — tool-call loop not ported yet |
| GET | `/api/lab/presets` | preset prompts |
| GET/POST/DELETE | `/api/lab/runs[...]` | chat transcript history |

Transcripts persist under `runs/` (gitignored). `workspace/` is agent scratch
(gitignored). Both are auto-created.

---

## Frontend modules (`llm_lab/frontend/`)

`GET /lab/assets/{path}` serves any file inside `frontend/assets/`, so the page is a modular shell
instead of one monolithic CSS/JS pair. `lab.html` loads each module **once**, in this order:

| Module | Owns | Talks to |
|---|---|---|
| `assets/lab_base.css` | design tokens, `.app`/`.sidebar` (320px) frame, scroll areas, responsive stacking | — |
| `assets/lab_components.css` | sidebar cards, engine deck, VRAM gauge, 2×3 bento telemetry, chat stage, thinking console, composer | — |
| `assets/lab_themes.css` | the 4 palette blocks, left-aligned `USER`/`LLM` role geometry + CSS `::before` badges | — |
| `assets/lab_themes.js` | `window.LabThemes`: theme allowlist, `#theme-1..4` hash bootstrap, `localStorage` (`lab_chat_theme`) | DOM only |
| `assets/lab_telemetry.js` | `window.LabTelemetry`: `updateVramGauge`, `updateTopHeader`, `updateRuntimePills`, `updateThinkBadge` | DOM only |
| `assets/lab.js` | production controller: models, `LAST_STATUS`, session/history, `CHAT_GEN` ownership, SSE chat, lifecycle requests, all event bindings | `/api/lab/*` |
| `assets/lab.css` | compatibility `@import` shim for legacy references to `/lab/assets/lab.css` | — |

Load order is markup first, then themes → telemetry → `lab.js`. `lab.js` is the only owner of model
selection, session history and network state; the helper modules never fetch or keep a second copy.
Assets are referenced with a `?v=6` cache-buster — bump it whenever a module changes.

Themes (clicked via `#theme-switcher`, persisted to `localStorage`, bootstrapped from `#theme-1..4`):
`cyber-cyan` (default), `emerald-amber`, `violet-rose`, `neutral`. Every theme keeps Pure White
(`#ffffff`) written text and swaps the chat-box surfaces/bars plus the thinking-console vibe.

Frontend contract test + real-browser harness:

```bash
python3 -m pytest tests/test_lab_frontend_v2.py -n 0 -q
python3 tests/lab_frontend_v2/harness.py --scenario ready --out /tmp/lab-harness/ready
python3 tests/lab_frontend_v2/harness.py --scenario offline --out /tmp/lab-harness/offline
```

`tests/lab_frontend_v2/fixture_server.py` serves this checkout's real `lab.html`/assets on an
OS-assigned loopback port with deterministic `/api/lab/*` answers (scenarios: `ready`, `offline`, `empty-models`, `missing-fields`, `delayed-models`,
`status-error`, `status-recovery`, `held-replay`, `sse-matrix`, `lifecycle-errors`, `models-network-error`) and never starts a real model server. The harness drives Chrome over
CDP (no playwright dependency) with real coordinate clicks, key events, slider drags and typing
(a Shift+Enter newline is inserted by the browser's own character event). The fixture chat modes
(`split-utf8`, `thinking_only`, `error`, `empty`, `interrupt`, `network-abort` — a broken chunked
transfer) and the lifecycle HTTP failures (409/503/500 `detail`) are driven through
`/fixture/control`. The harness exits 0 only when every assertion passes.

**`Ctrl+N`.** The new-chat shortcut works in an app window (`--app`). A normal browser tab keeps `Ctrl+N` for
itself and opens a new window, so the page never sees the key; the button's title says so. CDP key events skip
the browser's reserved shortcuts, so a passing harness check cannot show this. Only real OS-level keys can.

**Split UTF-8 proof (`--scenario sse-matrix`, writes `split_utf8_proof.json`).** Server sleeps cannot
decide what one browser read returns, because the kernel and Chrome merge neighbouring writes. So a
`split-utf8` chat writes one piece over real HTTP, then waits for `POST /fixture/split_release`. The
harness sends that only after a pass-through wrapper on `TextDecoder.prototype.decode` shows the page
consumed the piece, so no read can span a cut. The verdict comes from the decoder's recorded input and
the page state at each boundary, not from the cuts the fixture planned.

Five attempts each, every variant in its own fixture and browser:

| Variant | Break | Expected verdict |
|---|---|---|
| `real-controller` | none | accepted every time |
| `decoder-ignores-stream` | browser wrapper drops the `stream` option | rejected: U+FFFD in the output |
| `lab-js-drops-stream` | fixture serves `lab.js` without `{ stream: true }`, in memory only | rejected: U+FFFD in the output |
| `lab-js-drops-frame-tail` | fixture serves `lab.js` that discards the buffered tail, in memory only | rejected: next frame lost |
| `coalesced-with-broken-decoder` | one write plus the broken decoder: the text comes out correct | rejected: no partial codepoint delivered |

Driving `split-utf8` by hand stalls after the first piece unless something releases it (the fixture
closes the stream after 30 s). Send `{"chat_mode": "split-utf8", "split_delivery": "coalesced"}` to get
the same bytes in one write with no wait. `tests/test_lab_frontend_v2.py` checks the verdict logic
without a browser, so the normal test gate covers it too.

---

## Where conversations are stored (chat history)

Every chat you start in the Lab is saved as **one JSONL file per session**:

```
agent_observatory/llm_lab/runs/<session_id>.jsonl
```

- **`<session_id>`** = `<UTC-timestamp>_<hex>`, e.g. `20260701T003503_9c01c93f` — the id shown
  top-right of the chat and in the **Recent chats** sidebar.
- One JSON line per event (the user / assistant turns). Thinking traces go to a side-car
  `<session_id>.thinking.jsonl` (skipped in the Recent-chats listing).
- **`runs/` is gitignored and auto-created**, so it won't appear in `git status` — look on disk
  at `llm_lab/runs/` to find your chats. The dir resolves from
  `llm_lab/config.py` → `RUNS_DIR = LAB_ROOT / "runs"`.

**Keep / delete is already built in** — the sidebar's **Recent chats** list and its delete control
map straight onto `llm_lab/runs.py`:

| Action | `llm_lab/runs.py` function |
|---|---|
| new session id | `new_session_id()` |
| append a turn | `append_event(runs_dir, id, event)` |
| list chats | `list_sessions(runs_dir)` |
| open a chat | `read_session(runs_dir, id)` |
| **delete a chat** | `delete_session(runs_dir, id)` — refuses path-traversal, deletes the `.jsonl` |

All exposed through the `GET/POST/DELETE /api/lab/runs[...]` routes (see the API table above).

> Reused elsewhere: the planned **Holy Center / HoloChat** local-LLM companion stores its
> idea-room chats in **this same `runs/` store** (so keep/delete is shared, nothing new to build).
> 
---

## Run it

```bash
./setup.sh            # builds agent_observatory/.venv (includes the Lab's deps)
./start_suite.sh      # starts ptyd + observatory
# open http://127.0.0.1:8031/lab  → pick a model → Start → chat
```

Ensure the external prereqs (llama-server, nvidia-smi, models) are present —
`./setup.sh` prints a prereq check for them.

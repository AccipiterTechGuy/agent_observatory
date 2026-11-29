# The heads API — `/api/heads/…`

The Observatory's floating heads (HologramChat, the native desktop app in
`agent_observatory/heads/`) talk to the Observatory through this API and nothing else.
Router: `api/heads.py`, mounted unconditionally in `app.py`. Route index at runtime:
`GET /api/heads`.

**Every route delegates.** Each `/api/heads` route calls the handler the older endpoint runs
(right-hand column) and returns its response untouched. That is deliberate. The heads and the
Observatory's own pages must never disagree on what "the latest reply" or "a guarded send" is,
so `api/heads.py` holds no reply, guard or spawn logic of its own (tests:
`tests/test_heads_api.py`). The older endpoints stay as they are for the pages that use them.

| route | what the heads use it for | delegates to |
|---|---|---|
| `GET /api/heads` | route index (this surface, self-described) | — |
| `GET /api/heads/status` | set up? running? from where (pid, command line, package dir)? | `head_station.status` (= `GET /api/head_station/status`) |
| `POST /api/heads/restart` | restart the app from this checkout (Observatory button) | `bin/heads restart`, detached |
| `POST /api/heads/install` | menu entry + `hologramchat:` handler → this checkout | `bin/heads install` |
| `GET /api/heads/assignments` | which gallery head + per-engine voice map each lane (`cli`, `local_llm`) wears, plus `voice_settings` (the canonical speech settings, read in the SAME poll so engine and voice are never a torn pair) | `GET /api/talk/heads` + `operator_settings.effective_holo_voice` |
| `GET /api/heads/voice_settings` | the canonical speech settings `{tts_engine, stt_engine, silence_ms, revision, provenance, conflicts, choices}` | `operator_settings.effective_holo_voice` |
| `POST /api/heads/voice_settings` | the Station's Settings writes `{tts_engine?, stt_engine?, silence_ms?}` (strict; a refused value writes nothing) | `operator_settings.save({"holo": …})` — the store `POST /api/settings` uses |
| `GET /api/heads/voice_engines` | Kokoro / Chatterbox readiness + the allowed operations (read-only; a poll never installs or starts) | `GET /api/voice/engines` |
| `POST /api/heads/voice_engines/{engine}/{action}` | `install` · `repair` · `start` · `restart` · `stop` (Chatterbox only) · `cancel` · `validate-legacy` as a tracked job (202) | `POST /api/voice/engines/{engine}/{action}` |
| `GET /api/heads/voice_jobs/{job_id}` | one sound job's steps, state and log tail | `GET /api/voice/jobs/{job_id}` |
| `GET /api/heads/sessions` | the session list for selection (every live pane, its state) | `GET /api/terminals` |
| `POST /api/heads/sessions` | spawn a fixed-argv agent session `{agent}` | `POST /api/terminal/new` |
| `POST /api/heads/sessions/{addr}/send` | guarded send: `{text, enter, require_empty_composer, composer_ack, attachment_ids}` / `{key}` / `{keys}` | `POST /api/pane/{addr}/send` |
| `POST /api/heads/sessions/{addr}/stop` | server-gated stop `{hard}` (Esc / Ctrl-C only while PROCESSING) | `POST /api/pane/{addr}/stop` |
| `GET /api/heads/sessions/{addr}/reply` | the latest COMPLETE reply with its identity (`turn`, `input_seq`, `complete`, `hash`) | `GET /api/session_log/{addr}/latest_reply` |
| `GET /api/heads/sessions/{addr}/inputs?after=N` | the committed input ledger after seq N (follow typed turns, bind replies) | `GET /api/pane/{addr}/input_log` |
| `GET /api/heads/sessions/{addr}/image_support` | can this session take an image turn (Phase-0 adapter table: `{enabled, cli, reason, limits: {max_per_turn, …}}, plus `max_images` only for a CLI with a recorded failing test`) | `GET /api/pane/{addr}/image_support` |
| `POST /api/heads/sessions/{addr}/attachments?surface=station&gesture=…` | stage pasted/dropped screenshots in the session's draft (multipart `files`); returns their ids. Never types. The Station's Send then carries `attachment_ids` on `/send` above | `POST /api/pane/{addr}/attachments` |
| `DELETE /api/heads/sessions/{addr}/attachments/{att_id}` | discard one staged screenshot (chip ✕, session switch) | `DELETE /api/pane/{addr}/attachments/{att_id}` |
| `GET /api/heads/lab` | local-model Lab readiness `{ready, model, thinking}` (cheap) | `GET /api/lab/ping` |
| `POST /api/heads/lab/thinking` | the shared Thinking toggle `{on}` | `POST /api/lab/thinking` |
| `POST /api/heads/lab/session` | spawn the local-LLM agent bound to the Lab's loaded model | `POST /api/local_agent/lab` |
| `POST /api/heads/lab/chat` | persona chat with the Lab model (SSE) `{messages, session_id?}` | `POST /api/holy/chat` |

The same list, method and path, as `tests/test_heads_api.py` checks it:

- `GET /api/heads`
- `GET /api/heads/status`
- `POST /api/heads/restart`
- `POST /api/heads/install`
- `GET /api/heads/assignments`
- `GET /api/heads/voice_settings`
- `POST /api/heads/voice_settings`
- `GET /api/heads/voice_engines`
- `POST /api/heads/voice_engines/{engine}/{action}`
- `GET /api/heads/voice_jobs/{job_id}`
- `GET /api/heads/sessions`
- `POST /api/heads/sessions`
- `POST /api/heads/sessions/{addr}/send`
- `POST /api/heads/sessions/{addr}/stop`
- `GET /api/heads/sessions/{addr}/reply`
- `GET /api/heads/sessions/{addr}/inputs`
- `GET /api/heads/sessions/{addr}/image_support`
- `POST /api/heads/sessions/{addr}/attachments`
- `DELETE /api/heads/sessions/{addr}/attachments/{att_id}`
- `GET /api/heads/lab`
- `POST /api/heads/lab/thinking`
- `POST /api/heads/lab/session`
- `POST /api/heads/lab/chat`

**Speech settings** (which engine speaks, which engine transcribes, the hands-free pause) are
ONE server-owned preference in the operator settings store (`holo` block): the Station's
Settings tab and the Observatory's web Settings both read and write it, and the HGC Gallery
follows it. The app's own `config.json` `audio.tts_engine` / `stt_engine` / `silence_ms` are
legacy migration input only — the Observatory imports them once (recorded under
`holo.migration`) and never consults them again. The Station resolves a lane's voice for the
SELECTED engine on each new speech request (`controller.speech_identity`); `/tts_health.engine`
is the sidecar's implicit default and is never treated as the choice.

Session **selection** (which pane a lane talks to) is the heads' own state, kept in their
config. It is chosen from `GET /api/heads/sessions` and is authoritative even while that pane
is unavailable. Head **assignment** is the gallery's (`/gcg-gallery`), read through
`/api/heads/assignments`. Request/response shapes are those of the delegated handlers; their
docstrings are the reference (`api/pane_live.py`, `api/pane_actions.py`,
`api/gcg_gallery.py`, `llm_lab/router.py`, `api/holy.py`).

The client side is one table in `heads/session.py` (`HEADS_API`, `SESSIONS`, `LAB`, …,
`session_route()`). `heads/controller.py` (feed) and `heads/backends.py` (Lab bake) use it too.
`tests/test_heads_api.py::test_the_heads_package_calls_only_the_heads_api` fails on any other
`/api/` literal in `heads/`. The avatar documents the heads' WebKit views load
(`/head_animator/shell_lab/…`) are page assets, not API.

Before the move, the client also had `copy_tail()` → `GET /api/pane/{id}/copy` and
`scrollback()`. Neither had a caller, and `/api/pane/{id}/copy` does not exist on the server,
so both were removed rather than given heads routes.

## Restart and setup

```bash
agent_observatory/bin/heads restart [--station|--heads]   # pick up a code change
agent_observatory/bin/heads status                        # pid, command line, import path, entries
agent_observatory/bin/heads install                       # menu entry + hologramchat: handler
```

`restart` sends SIGTERM to the running instance. That triggers the app's staged clean quit,
which releases the microphone, the outputs and the hotkey grabs. `restart` then waits for the
instance lock to free and starts this checkout's package again, in the presentation it was
showing. If the caller lacks the desktop-session variables (`DISPLAY`, `XAUTHORITY`, …), it
copies them from the instance it replaces. The same action is available as the **Restart
heads** button on the Observatory HologramChat page (`POST /api/heads/restart`) and in the
Station (Settings).

## Voice and the router stay direct

The heads call the voice sidecar (`:8178` `/transcribe`, `/speak`, `/tts_health`,
`/tts_catalog`, `/warm_stt`) and the local model router (`:8700`, OpenAI-compatible) directly.
They do not go through this API. Measured on this host, 2026-10-25 16:50, with the live
services:

| path | p50 | p95 |
|---|---|---|
| sidecar `GET /tts_health`, direct | 0.8 ms | 0.9 ms |
| one Observatory hop, its cheapest route (`GET /api/lab/ping`) | 24.1 ms | 29.4 ms |
| Observatory `GET /api/terminals`, the same event loop under its normal load | 996 ms | 2498 ms |
| sidecar `POST /speak` (Kokoro), 21 chars → 70.7 KB WAV | 431–445 ms (TTFB ≈ total) | |
| sidecar `POST /speak`, 124 chars → 340 KB WAV | 1395–1454 ms | |

A 20 s utterance is a 640 KB upload to `/transcribe` (16 kHz mono s16).

Routing voice through the Observatory would add at least one hop (+24 ms p50, 30× the direct
health read) to every chunk of a reply and to every transcription. It would also copy every
WAV through the Observatory's event loop, the same loop that spends up to 2.5 s answering
`/api/terminals`, so a busy board would delay speech. Neither path needs anything the
Observatory knows: the voice, the engine and the lane come with the request. The router is
a separate service with its own streaming API, like the sidecar, so the Observatory has
nothing to add there either. The Lab bake (`/api/holy/chat`) is an Observatory feature, so it
goes through `/api/heads/lab/chat`.

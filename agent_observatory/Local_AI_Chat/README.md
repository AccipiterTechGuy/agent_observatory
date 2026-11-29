# Local_AI_Chat — Holy Center

> **Note:** written for an earlier port layout. Where this page names `80xx` ports, today's are
> observatory **:8131**, ptyd **:8132**, standalone web **:8121** / ptyd **:8122**, VTT **:8177**,
> STT sidecar **:8178**.

The self-contained home for the **local-LLM / Holy Center** side of the observatory.
The local model here is not a coding genius — it is a warm **idea baker** that helps
the user shape a messy idea into a clean, structured **launch spec**. A validator
gates that spec and a **crew** of coding agents does the real repo work.


## What lives here

| Path | What it is |
|---|---|
| `system_prompt.md` | The **idea-baker persona + tool rules** — the verbatim block fed to the local model. Shown + editable on the LLM side of the UI. |
| `examples/` | Worked **few-shot tool examples**, one scenario per file. Concatenated onto the persona (name order) to build the /talk system prompt — edit/add a file to change tool behavior with zero persona edits. |
| `tools.py` | The local model's **four allowlisted tools** (`list_plans` / `read_plan` / `read_result` / `launch_crew`): the fenced-JSON call parser, the dispatcher, and the CODE stamp-gate on launch. |
| `chat_tools.py` | The **/talk tool loop**: `complete_once` (one non-streaming model turn) + `run_tool_chat` (the async round loop that weaves tool calls into the reply and yields SSE frames). |
| `spec_schema.md` | Human-readable **launch-spec contract**: the six required fields, the YAML shape, and the post-run result-report shapes. |
| `spec_schema.py` | Pure module (PyYAML + stdlib only): schema constants, `parse_spec_yaml(text)`, `validate_spec(dict)`. Seeds the later full validator. |
| `holy_api.py` / `spec_io.py` / `validator.py` / `crew_registry.py` / `launch_bridge.py` / `stamps.py` / `persona.py` | The service layer + primitives the UI routes and the tool loop compose. |
| `specs/` | Where saved launch specs, stamps (`<slug>.stamp`), and result reports (`<slug>.result.yaml`) land as local files. |

## The flow (from the plan)

```
messy human idea
  -> local LLM (idea baker) bakes it into a clean launch spec  [system_prompt.md]
  -> validator checks required fields + format                 [spec_schema.py -> later: validator/]
  -> if valid, the selected crew starts                        [later: crew_registry + launch_bridge/]
  -> coding agents do the heavy lifting
  -> crew returns a pass/fail result report
  -> the local LLM reads it and explains it back to the user
```

## Using the schema seed

```python
from Local_AI_Chat.spec_schema import parse_spec_yaml, validate_spec

spec = parse_spec_yaml(llm_reply_text)   # pull the yaml block out of the reply
problems = validate_spec(spec)           # [] means valid, else human-readable errors
if not problems:
    ...  # hand the clean spec to the launch bridge (later package)
```

Both functions are pure — no filesystem, network, crew, or model access. A launch
spec describes **what should be done**, never runtime status; `validate_spec` flags
status/progress keys as unknown so half-baked specs never launch a crew.

## The /talk tool loop (row 14)

On the `/talk` local side the model can call four tools. We deliberately do **not**
rely on llama.cpp / OpenAI native function-calling — whether it works depends on the
loaded GGUF's chat template and small models drive it unreliably. Instead the model
emits a tool call as a **fenced JSON block**, a convention any model can follow and
that worked examples teach far better than a schema:

````text
```tool
{"tool": "read_plan", "args": {"slug": "add-avatar-mood-dropdown"}}
```
````

`tools.parse_tool_call` is forgiving (accepts `tool`/`name` keys and
`args`/`arguments`/`parameters`, plus an untagged JSON block that names an
allowlisted tool) but never mistakes a ```yaml``` spec-bake block for a tool call.

**The launch gate is code, not prompt politeness.** `launch_crew(slug)` refuses any
unstamped slug via `stamps.is_stamped` before it will build a launch, then re-runs
the full `validate_launch` gate. It only ever **executes for real** when the
**Crew sending** lane is ON (see *Operator lanes* below); otherwise it is a dry run and
says so (returning the exact `crewctl` argv it *would* run). The four tools:

| Tool | Args | Does |
|---|---|---|
| `list_plans` | — | list the cooked plans (slug, name, stamp state) |
| `read_plan` | `slug` | one plan in detail + its stamp/validation state |
| `read_result` | `slug` | the crew's pass/fail result report (or "pending") |
| `launch_crew` | `slug` | **stamp-gated** launch — dry-run unless armed |

The loop (`chat_tools.run_tool_chat`) yields transport-agnostic frames
(`delta` / `thinking` / `tool_call` / `tool_result` / `head` / `usage` / `done` /
`error`); `app.py`'s `/api/holy/chat` is thin glue that assembles the prompt, binds
the model call, encodes frames to SSE, and persists. A `launch_crew` call emits
`head` phases (`working` → `finished`/`error`) that drive the avatar.

### Operator lanes (row 16) — `lanes.py`

Arming used to live in the `HOLY_CENTER_ARM_LAUNCH` env var; it now lives on
**`/settings` → 🏛 Holy Center — Local LLM**, split into two independent switches
(both default **ON**), read at **call time** so a toggle takes effect with no restart:

| Lane | Default | OFF gates |
|---|---|---|
| **Local LLM planning** | ON | `save-plan` route + `list_plans` / `read_plan` / `suggest_crew` tools + the /talk bake bar (they refuse with a "planning disabled in Settings" message; `/talk` chat + `read_result` still work) |
| **Crew sending** | ON | `launch_crew` execution — it always **dry-runs** (shows the argv, starts nothing) and the tool result says "crew sending disabled in Settings" |

The stamp is still the real per-plan gate, and **stamping stays a human-only desk
action** — never a setting, never a tool. `Local_AI_Chat/lanes.py` reads the
lanes from the shared operator-settings store (`operator_settings.store.effective_holy_center`)
and is consumed by `holy_api` (save-plan), `tools.run_tool` (planning tools + launch), and
`app.py` (`/api/holy/chat` arm decision + the `/api/holy/lanes` UI endpoint). Both readers
**fail open** to the default-ON so a settings glitch never bricks `/talk`.

**Emergency floor.** Booting the server with `HOLY_CENTER_ARM_LAUNCH=0` **forces Crew
sending OFF** regardless of the setting (a hard brake for incidents); the saved choice is
kept but ignored until the env var is cleared and the server restarts. Any other value —
unset, `=1`, … — leaves the setting in charge (a legacy `=1` from the old arming scheme is
simply inert, since the lane already defaults ON).

### Live acceptance runbook (human — briefing steps 3–6)

The automated suite (`tests/test_holy_center_tools.py`) proves the loop, the code
stamp-gate, dry-run safety, prompt assembly, and the full SSE wiring **through the real
ASGI app** — with the model + Lab mocked, so it never swaps a model or touches a pane.
The remaining checks need a controlled environment and are the human's live acceptance,
because they would otherwise disturb live services:

1. **Real-model tool E2E (step 3).** Load a **≥12B** chat model in the Lab (operator's
   baker policy — a small/guard model won't drive tools reliably; the box's default
   `nullguard-gemma4-e4b` is ~4B and unsuitable). Start the observatory on a **temp
   port** `:18031` from this worktree, open `/talk` (local side), and:
   - ask *"what plans do we have?"* → it calls `list_plans` and answers from the result;
   - ask it to launch an **unstamped** plan → it reports the code refusal;
   - stamp the plan on `/plan/<slug>` → ask again → **dry-run** launch explained in chat
     (turn **Crew sending** OFF in Settings, or boot with the `HOLY_CENTER_ARM_LAUNCH=0`
     floor, so testing never sends a real crew). Paste the conversation + the tool-call SSE frames.
2. **Avatar states (step 4).** During a (mocked) running launch the local head shows
   `working`; on the result it flashes `finished`/`error`, then settles to idle —
   read the `#talk-local .hs-state` chip or screenshot each phase.
3. **Mouth/liveness (step 5).** HISTORICAL: `scripts/verify_talk_mouth.py` drove the browser
   `/talk` page, retired on 2026-10-30 with the browser HologramChat (the script went with it); the
   desktop app's head view is checked with its own `heads/qa` proofs. It had to PASS, plus one
   determinism probe. NOTE: run this against a
   **dedicated** temp instance — a second full app process also starts the pane-driving
   `loop_engine` + poller, so don't leave it up alongside live agent panes.
4. **Arm a real launch (step 6).** Leave **Crew sending** ON in Settings (the default),
   make sure no `HOLY_CENTER_ARM_LAUNCH=0` floor is set, stamp a real tiny plan, ask the
   model to launch it, and watch `/crew`. The first real launch is the human's, by design
   (one crew at a time).

# Adding a new agent CLI to the Observatory — the recipe + the traps

Derived from wiring **Kimi** (and the wavefront/grok rounds). Adding an agent is ~12 touchpoints
across a handful of files. Do them in this order; the **detection** + **source ternary** steps are
where it silently breaks.

Currently wired (9): claude, codex, opencode, qwen, antigravity (Gemini), hermes, grok, **kimi**,
wavefront (Local LLM). Installed-but-not-wired: `gemini` (plain CLI — Antigravity covers Gemini),
`cursor-agent`.

---

## Step 0 — RECON FIRST (the #1 lesson)
**Never guess the parser.** Spawn the CLI via raw ptyd and capture the *rendered* screen, for both
`hi` and a code task ("create snake.py"):
```
curl -s -X POST :8132/sessions -d '{"argv":["/path/to/cli","--flag"],"cwd":".../sandbox","cols":300,"rows":300}'
# send text + \r via POST :8132/sessions/<id>/input {"data":"..."} then {"data":"\r"}
# read GET :8132/sessions/<id>/snapshot?render=plain  (the "bytes" field; strip ANSI + \x08)
```
Learn: the **user-prompt marker**, the **reply format**, how **tool calls** + **code/diffs** render,
the **chrome** (banners, input box, spinners, status bar, control bytes), and whether it
**scrolls / repaints / thinks**. The parser is 100% determined by this.

Gotchas seen: the pyte capture **strips colour**, so if a model distinguishes *reasoning* from
*reply* only by dim/bright (Kimi), you can't filter it in the parser → **disable thinking at the
source** (`--no-thinking`). If the model delivers the reply via a *tool* (wavefront `finish`),
capture that tool's message as the reply.

## Step 1 — spawn wiring
- `observatory/config.py` `AGENT_ARGV["<kind>"] = [str(Path.home()/".local"/"bin"/"<kind>"), "--flags"]`
  (absolute path = PATH-independent in the spawn env). Validation = "must be an AGENT_ARGV key".
- `+ <Kind>` button in **both** `templates/live.html` and `templates/live_pty.html`
  (`<button class="btn new-term" data-agent="<kind>">+ <Kind></button>`).

## Step 2 — the parser `observatory/<kind>_transcript.py`
Emit the shared `❯ user` / `● assistant` marker stream. **History-kind** if it scrolls/repaints
(serve the clean stored chat, not the size-dependent live screen). Chrome rules must match
**STRUCTURE, not a token**, and **each rule gets a regression test that real prose SURVIVES**
(the over-broad-regex trap bit us repeatedly). Strip control bytes (`\x08` etc.) in the clean step.

## Step 3 — routing + source in `app.py` (the wavefront-P2 family — easy to half-do)
- `_screen_parser_for`: `if m("<kind>"): return <kind>_transcript_mod.parse, "<kind>"` (+ the import).
- `is_<kind> = agent_kind == "<kind>" or command_kind == "<kind>"`.
- Add `<kind>` to **all of**: the `_parser` ternary, the `_pkind` ternary, **the `source` ternary**,
  `no_jsonl_runtime`, `_is_history_kind` (both lists), `terminal_kinds`, the empty-parse `pending`
  guard (`if is_grok or is_kimi: return [], "pending"`), and the archive-sweep `parser` routing.
- **TRAP:** if the kind is in `no_jsonl_runtime`, its `source` branch MUST come **before**
  `else "hermes" if no_jsonl_runtime` — else it mistags `hermes` and routes through the wrong cache.

## Step 4 — extractors (3-way split: chat / tool_calls / code)
- `observatory/<kind>_tool_call_history.py` → `extract_tool_calls(lines) -> [{tool,target,status}]`.
- `observatory/<kind>_code_history.py` → `extract_code_changes(lines) -> [{tool,file_path,diff}]`
  (diff is `+code`/`-code`, line numbers dropped).
- Register both in `observatory/history_extractors.py` `_REGISTRY` (and bump the count in
  `tests/test_phase_d_wiring.py::test_history_extractors_module_is_pure_imports`).
- `config.CHAT_HISTORY_ARCHIVE_KINDS += "<kind>"`.

## Step 5 — DETECTION (the biggest trap — it failed TWICE for both wavefront and kimi)
ptyd only knows claude/codex/shell, so most agent CLIs report `agent_kind="shell"` and often
**`pid: None`**. There are **two independent detectors**:
- **`holo_terminal._agent_kind_of(sess)`** — keys on `os.path.basename(argv[0])`. **THIS is what the
  archive SWEEP uses** (`list_panes_rich`). Without a case here, the sweep sees `shell`, skips the
  pane, and **never stores the reply / tools / code**. Add `if basename(argv[0])=="<kind>": return "<kind>"`.
- **`transcript._agent_process(pid)`** — keys on comm/cmdline; used by the on-view `/api/session_log`.
  Add a cmdline match (e.g. `"<kind>-cli" in cmdline`). (For a uv-tool python script, comm is
  generic `python3`, so match the cmdline, like qwen.)
- **`config.CHAT_HISTORY_ASSISTANT_SOURCES += "<kind>"`** — else `is_trusted_source` is False and
  the on-view chat-history sync **silently skips persisting** the replies.

## Step 6 — frontend badge / source label (`static/app.js`)
Add `<kind>` to: `KIND_BADGE_AGENTS`, `KNOWN_AGENTS`, `KNOWN_RUNTIMES` (the Gallery avatar selector),
the `roleInfo` label map (`source === "<kind>" ? "<Kind>"`), `isTranscriptSource`, the
`isReflowSource` list (full-screen TUIs hard-wrap), and the live-roster kind list.

## Step 7 — gallery avatar
`KNOWN_RUNTIMES` (step 6) makes the **wavefront/kind selector** appear in `/gallery`; the operator
assigns the avatar there (it persists to the gitignored `operator_settings.yaml` `runtime_map`; the
bot_target lives in the tracked `gallery_manifest.json`). No free avatar sets — share or add one.

## Step 8 — verify + tests
Live: `+ <Kind>` → `hi` (clean, `source: <kind>`) → snake (reply + `tool_calls` Shell/Write + a
`code_history` diff + file on disk), screenshot. Add `tests/test_<kind>_transcript.py` (parser
clean + extractors + `_screen_parser_for` routes here). Full suite green.

---

## The recurring traps, condensed
1. **`_agent_kind_of` (sweep) ≠ `_agent_process` (on-view)** — both need the kind, ptyd says "shell"
   + pid None. Miss `_agent_kind_of` → nothing is ever stored.
2. **`source` ternary before the `hermes`/`no_jsonl` fallback**, and **`CHAT_HISTORY_ASSISTANT_SOURCES`**
   — miss either and replies don't persist (tagged `pty`/`hermes`).
3. **Chrome = structure not token**, every rule with a "prose survives" test.
4. **Re-wrap dedup**: the same reply captured at different PTY widths re-wraps → `_turn_compatible`
   compares whitespace-normalized so the copies collapse (fixes "reply shown 3-7×" for ALL history kinds).
5. **Thinking/finish models**: disable thinking (`--no-thinking`) if reasoning is colour-coded, or
   capture the finish-tool message as the reply.
6. **Inspect the rendered screen** (`holo_terminal.capture`) before adding a rule — a "merge" is
   usually a layout artifact (re-wrap, a right sidebar, a plain prompt-echo), not a missing rule.
7. **Busy-token reused at BOOT** (`_PROCESSING_PATTERNS`): confirm the runtime prints its busy token
   ONLY during a turn — claude/codex reuse `esc to interrupt` in their MCP-startup banner
   (`Starting MCP servers (0/2): … (0s • esc to interrupt)`), so a freshly-spawned pane read
   PROCESSING → working → finished with no turn ever run. Fix = a line-anchored MULTILINE pattern
   that excludes the boot line (`^(?!.*Starting MCP servers).*esc to interrupt`), not a bare token.

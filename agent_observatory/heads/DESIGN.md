# Floating Head Station — design + verified contracts

> **2026-10-30:** the browser HologramChat this design was ported FROM (`startTalk`,
> `talk.html`, the browser half of `voice.js`) has been retired; the line references below are
> historical (git history before train 2026-10-30_0001). The speech settings named in §5
> (`obs.talk.vadSilenceMs`, `audio.silence_ms`, …) are now one server-owned setting shared with
> web Settings.

> **2026-10-25:** the endpoints below are the ones probed when the app was designed. The heads
> now call only the Observatory's heads API, `/api/heads/…`. Each of its routes delegates to
> one of these handlers, and the table in [../docs/heads_api.md](../docs/heads_api.md) maps
> them.

Status: live-probed 2026-10-20 on the real desktop. This file records the
contracts this package depends on; line refs are into
`agent_observatory/static/app.js` (6738L) and `static/voice.js` at HEAD
`b18e47e` unless noted. Deep spec inventory (from reading startTalk) is
inlined in §3–§5.

## 1. Toolkit (probe-verified, not assumed)

- System python `/usr/bin/python3` (3.12) with `python3-gi`, GTK3 3.24.41,
  WebKit2GTK 4.1 (2.52.6), GStreamer 1.24, Keybinder3 GIR, python3-xlib.
  The venv python has none of these — always launch with `/usr/bin/python3`.
- PROVEN on this host (RTX 3090, Cinnamon/X11, PipeWire): a transparent
  GTK3 window + `WebKit2.WebView` (RGBA visual + `set_background_color(0,0,0,0)`)
  renders the real shell_lab v2 avatar with GPU WebGL; the desktop composites
  cleanly to the head silhouette — no black box, no white box, no chrome.
  Default env (DMABUF renderer ON) worked; `WEBKIT_DISABLE_DMABUF_RENDERER=1`
  also worked but is NOT required.
- Head renderer contract (`head_animator/shell_lab/avatar_controller.js`):
  load URL `<obs>/head_animator/shell_lab/lumencore_avatar_v2.html?head=<slug>&name=<name>`;
  drive via `window.postMessage({type:'holo-phase', phase}, '*')` and
  `{type:'holo-mouth', rms}` (ENV_GAIN 4.0 internal; rms fresh-feed overrides
  the procedural mouth; stale feed falls back to `speechAmp`). Phases:
  idle|thinking|working|talking|sleeping (also maps long_idle→sleeping).
  NOTE: targetOrigin must be `'*'` — an invalid origin string throws
  DOMException SyntaxError inside the WebView.
- Live pane feed: `GET /api/terminals` → `{terminals:[{pane_id,title,command,
  agent_kind,visual_state,talk_kind,dead,active,last_activity,...}]}`;
  `visual_state` ∈ idle|working|thinking|long_idle|waiting|done.
  `GET /api/talk/heads` → `{ok,heads:[{slug,name,voices{engine:id},avatar_url,
  ...}],assignments:{cli, local_llm}}`.
- Sidecar `:8178`: `/tts_health {ok,engine,available}`, `/tts_catalog`,
  `POST /speak {text,voice?,engine?,lane} → audio/wav | 204 | 502(pinned) |
  503(down)` + `X-TTS-Engine` header; `POST /transcribe multipart
  audio=<clip> engine=<parakeet|nemotron|> → {ok,text,engine,requested_engine,
  model}`; `POST /warm_stt {engine}`; `GET /speak_log`.

## 2. Process model

ONE process owns everything per lane (card C "one controller"): GTK main loop
+ WebViews; GStreamer audio on dedicated GLib threads with `idle_add`
migrations; Observatory polling thread. Floaters and the Station window are
views over `StationController`. Hotkeys are global via Keybinder3 in the same
process. Single-instance flock = no duplicate microphones/overlays/grabs.

Audio ownership is NATIVE (not WebView): WebViews never call getUserMedia;
capture (pulsesrc, echo cancellation via webrtc-effect or 3A), STT/TTS HTTP,
playback (pulsesink + appsrc) and hotkey grabs live in Python. This is the
card's "desktop application/native audio layer controls capture, playback,
hotkeys" requirement.

## 3. Guarded send + turn identity (port of app.js startTalk)

- Send: `POST /api/pane/<pane_id>/send`, body `{keys:["<text>","Enter"],
  guard_approval:true}` (JSON). Success `{ok:true, delivered:true}`.
- Fail-closed 409 `{ok:false,hermes_approval:true}` → never deliver; tell the
  operator to answer in the pane. Mid-sequence 200 `{ok:false,delivered:true,
  hermes_approval:true}` → delivered but pending approval; don't treat the
  next tail as this turn's reply.
- `POST /api/pane/<id>/keys {keys:["Escape"]}` = soft stop; `{keys:["ctrl+c"]}`
  = hard stop (stop-word tiers map to exactly these).
- Send-once guard (`_sendInFlight`) + 150 ms settle before capture.
- Epoch discipline: `speakEpoch={paneId,text,capturedAt}` captured ONLY at the
  real send; every later await re-checks it. Mute/selection-switch/pane change/
  cancel → `epochToken++` and in-flight continuations bail at every hop
  (prefetch resolve, play start, end). A late callback must never revive
  obsolete speech.
- Current-final rules (`/api/session_log/<sid>?limit=N&order=asc`):
  - codex: rows `role=="assistant" && meta?.phase=="commentary" && text`
    non-empty → join newest 3 with spaces = final.
  - claude/hermes: latest row `role=="assistant" && !meta.command` →
    `stripCopyableText`; if it ends with the prompt glyph, the tail is
    `stripCopyableText(copy_tail)`; final = `visibleCopyTail(tail, text)`
    (ANSI strip incl. OSC/charset sequences, box-drawing `╭─┬╆▒` strip,
    then strip `❯`-prompted lines, keep the LAST substantive line).
  - freshness: only accept content whose source updated within
    `capturedAt + max(45s, generation-aware wait)` (see §5 timing); stale →
    "still working", don't speak the old turn.
  - `memory:` citations are stripped from any spoken text:
    `(?:⟨|<)memory:[^<>\n]*(?:>|>)[ \t]*\n?` → "" (both bracket forms).
- Sid resolution: `GET /api/chat_history/<pane_id>?limit=1` → `d.item.sessionId`
  (terminal) or `d.item.meta.agentSessionPath` (codex; sid = path tail).

## 4. Voice loop (port of createMic + the 1.5 s VAD)

- Native capture pipeline (GStreamer): pulsesrc device=<chosen>
  → audioconvert → audioresample → capsfilter s16le/16k/mono (STT uploads are
  16 kHz WAV; browser path used webm/opus — VTT sidecar sniffs content, verified
  contract = multipart field `audio`). webrtcechoprobe/echo-cancel:
  `webrtcechoprobe` + `echo-cancel` element if available; else AEC-less and
  rely on isBotSpeaking gating like voice.js does (lvl=0 while bot talks).
- Silence-before-send: browser default 1.5 s (obs.talk.vadSilenceMs, clamp
  500-5000; browser dropdown [400,600,800,1200,2000,3000], stored default 3000 when unset
  (app.js 5621-5633; voice.js fallback 3000). Desktop: config `audio.silence_ms` default 3000.)
  RMS threshold 0.020 on the same 80 ms window.
- PTT: button/hotkey down = start once; up = stop once → transcribe → guarded
  send. Lost-release recovery: any keyup/timeout while recording finalizes.
- Channel mode: continuous segmentation identical (begin on RMS≥0.020, end
  after silence_ms, drop clips whose payload would be <~50 ms).
- Stop-word gate: runs on the transcript, leading-token match, hard set
  checked first (voice.js STOP_HARD/STOP_SOFT), only while PROCESSING, 250 ms
  debounce, tier→keys as §3. Soft/hard also cancel pending speech (HoloVoice.
  cancelAll).
- Engine switch (`parakeet|nemotron`): optimistic; on transcript `engine` !=
  requested → announce + adopt server truth. `POST /warm_stt` on pick change.

## 5. Reply → speech timing + channels

- HoloVoice-equivalent native channel per lane ("agent", "local"): own abort
  (in-flight fetch), own playback sink, own epoch, per-head voice resolution
  `pick = HoloVoice.resolveVoicePick({engine: Settings engine, voices:
  head.voices})`. Kokoro chains (degrade); pinned engine+voice fails honestly
  (502 → error state, never substitute). Timeout budget: flat 20 s, or for
  slow engines 20 s + len*msPerChar{chatterbox 40,kokoro 48}, cap 180 s.
- kokoro: short first chunk (speechChunks: ≤100 chars first, ~180 after),
  prefetch exactly one ahead, play clip N while fetching N+1, one cancel
  token for the whole utterance.
- first-ready → speak IMMEDIATELY (no wait-vs-speak race), gated by the
  150 ms settle. While speaking, pump RMS envelope → holo-mouth at ~30 Hz.
- Timing measurement: timestamps at speech-end, transcript, send, final-ready,
  first audio, mouth end → median/max over ≥5 real replies, plus fresh browser
  baseline on the same workload (report in evidence/).

## 6. Hotkeys (Keybinder3)

`Keybinder.bind(accel, cb)` global; `Keybinder.on_change`? — conflicts:
bind returns False when taken → actionable error, keep previous binding.
Unbind old on rebind. No logging: Keybinder binds specific accelerators only.
PTT: press→down once (ignore XKB autorepeat: ignore repeats within 500 ms of
the initial press), release event not delivered by Keybinder3 → treat a
`<...>`-independent key-release via a 300 ms no-repeat watchdog OR
`Keybinder` `bind` on keydown + a hidden global X grab for release…
DECISION: use Xlib XInput2 raw key events for precise PTT down/up instead of
Keybinder for PTT (Keybinder only for the channel toggle), because Keybinder
3 gives no release events. Xlib: XInput2 rawkeycode select on root; still no
logging of other keys' content (we only watch our keycode).
Alternative if XI2 unavailable: X core `record`… prefer XI2.

## 7. Station window

Native GTK (same controller). Functional surface = /talk parity (spec §2 of
startTalk inventory): pane combo (live filter by agent_kind), spawn button
(`POST /api/terminal/new {agent}` where supported), typed input + guarded
send, transcript panel (session log entries + copy tail), stop soft/hard,
engine pick (voice-IN + voice-OUT), silence slider, per-lane head/voice
display (read from assignments; editing stays on the Gallery page like
/talk), mute, device pickers with live levels + playback/mic test, second-head
checkbox, position/size, hotkey editor with registration status, service
readiness + recovery. Closing keeps floaters alive; Quit is explicit.

## 8. Milestones

M1 visuals+controls+config (this commit): floating head real mesh/phases,
grab-handle drag + persistence, dodge+poke with control suppression, round
buttons with state feedback, single instance, launcher, selftest, live QA
driver (XTEST) + screenshots.
M2 audio engine + session client + voice loop: end-to-end round trip
app-capture → STT → guarded send → final → TTS → mouth.
M3 hotkeys (XII2/XInput2 PTT + Keybinder toggle) + Station full UI.
M4 extraction/migration, install, timing baseline, evidence/REPORT.

The browser resumes the AudioContext, handles dead tracks, cancels pending grants,
and reports microphone errors. The desktop uses an epoch token to cancel pending
grants, clears the listening label when the track ends, and reports denied or busy
microphones on the button.

## 9. Corrections absorbed from the deep inventory (2026-10-20 late)

* The browser stop-word/STOP path is `/api/pane/<id>/stop {hard}` (implemented desktop-side;
  raw keys only for prompt answers).
* Muffin: DOCK type hint is what floats ABOVE fullscreen (pet README 179-180) — but DOCK
  windows are invisible to gnome-screenshot/ffmpeg root grabs (pet evidence/HANDOFF.md:77-78).
  The overlay therefore uses UTILITY + keep_above (visible in root captures, above normal
  windows; fullscreen stacking is the documented trade-off; per-XID GdkX11 grab pattern is
  available from the pet's evidence/grab_pets.py if DOCK is chosen later).
* Input shape must be re-asserted after realize/map-event (WM can reset); overlay does it.
* Wayland is refused at startup (exit 78) — X11 semantics (input shape, keep-above, XI2).
* `sendNotice` nuances for the next pass: d.submitted===false outranks everything and must
  keep the typed text unclaimed ("NOT SUBMITTED" — merged-prompt guard); chat_history_skipped
  entries with .queued = busy note, without = bad note.

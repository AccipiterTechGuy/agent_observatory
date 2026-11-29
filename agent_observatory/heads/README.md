# heads — the Observatory's floating heads (HologramChat)

Desktop HologramChat with **native voice**: one floating transparent 3D
talking head above the desktop (replacing the dragon as the daily companion),
a checkbox for the second local-LLM head, and a gear button into the Station
window. The 3D heads are the real HologramChat HGC-gallery avatars; capture,
STT/TTS, playback and hotkeys are owned by this native app, not a browser.

> **macOS (added 2026-11-11):** the GTK app below is the Linux client. On a Mac,
> `./install.sh` builds a native SwiftUI/AppKit HologramChat into `~/Applications` from
> [`platform/darwin/`](platform/darwin/README.md); the same `bin/heads` verbs
> (`install | status | start | stop | restart | --station | --heads`) drive it, and it reuses
> this package's controller, voice loop and guarded sends through a private bridge.

## Launch, restart, set up

The heads run straight from the repository. On Linux nothing is copied or installed
(`bin/heads install` only writes the menu entry and link handler). On macOS
`bin/heads install` compiles the native app and puts `HologramChat.app` into
`~/Applications`; its Python side still runs from this checkout:

```bash
agent_observatory/bin/heads                  # start (head mode); a second launch hands off
agent_observatory/bin/heads --station        # start in / switch to Station mode
agent_observatory/bin/heads restart          # after a code change: stop + start this checkout
agent_observatory/bin/heads status           # pid, command line, import path, entries (JSON)
agent_observatory/bin/heads install          # menu entry + hologramchat: link handler
# equivalent without the launcher (-P keeps the cwd off sys.path, so PYTHONPATH names the package):
PYTHONPATH="$PWD/agent_observatory" /usr/bin/python3 -P -m heads
```

A code change reaches the running heads with **one** restart. You can do it three ways:
`bin/heads restart`, the **Restart heads** button on the Observatory HologramChat page
(`POST /api/heads/restart`), or **Restart heads** in the Station's settings. It stops the
running instance cleanly (microphone, outputs and hotkey grabs released), waits for the
instance lock, and starts this checkout's code in the same presentation. `bin/heads install`
writes the menu entry and the `hologramchat:` handler so they run this checkout's launcher. It
also refreshes the autostart entry if you opted in. Run it from the main checkout, not from a
worktree; it warns if you don't. The Observatory page has a **Set up** button for the same
thing.

The Observatory API the heads use is `/api/heads/…`, documented in
[`agent_observatory/docs/heads_api.md`](../docs/heads_api.md). Every route delegates to the
handler the older page endpoints run, so the heads and `/talk` share one reply/guard logic.

Requires the **system python** (`/usr/bin/python3`) — it carries the GTK3,
WebKit2GTK-4.1, GStreamer and Keybinder GI bindings. New runtime dependencies
beyond what the suite already ships: `python3-gi`, `gir1.2-webkit2-4.1`,
`python3-gi-cairo`, `gir1.2-keybinder-3.0`, `python3-xlib`, GStreamer Pulse
plugins (`gstreamer1.0-plugins-good`), `pactl` (PipeWire). All present on this
host; Debian names above.

Services used (already running, none cloned): Observatory `:8131` through
its heads API `/api/heads/…` (sessions, guarded send/stop, replies, input
ledger, head assignment, Lab), plus the head avatar assets; voice sidecar
`:8178` (`/transcribe`, `/speak`, `/tts_health`) and VTT `:8177` behind it;
local router `:8700` for the baker lane. Voice and the router are called
directly, not through the Observatory, for latency (measured: see
`docs/heads_api.md` "Voice and the router stay direct"). Observatory **must** be up (it is the
product backend); if it is down the heads show an error pill, never a blank.

## Files & state

* config: `~/.config/desktop_head/config.json` (atomic saves) — window, devices, hotkeys,
  local model, longest-message limit. **Not** the speech engines or the pause: those are ONE
  server-owned setting (operator settings `holo` block: `tts_engine`, `stt_engine`,
  `silence_ms`). The app reads it in every feed poll (`GET /api/heads/assignments` →
  `voice_settings`) and writes it with `POST /api/heads/voice_settings`; Observatory web Settings
  edits the same values. This file's old `audio.tts_engine` / `stt_engine` / `silence_ms` are
  imported ONCE by the Observatory (recorded under `holo.migration`) and are only the bootstrap
  before the first poll. A lane's voice is resolved per request for the SELECTED engine
  (`controller.speech_identity`); the sidecar's `/tts_health.engine` is never the choice.
* speaking-engine readiness and the Install / Repair / Start / Restart buttons (Settings →
  Voice) call `GET /api/heads/voice_engines` and `POST /api/heads/voice_engines/{engine}/{action}`.
  These are tracked jobs in `suite_control/voice_ops.py`, which reuses `suitectl`.
* log: `~/.local/state/desktop_head/heads.log`; lock: `instance.lock` there
  (single instance: no duplicate microphones/overlays/hotkey grabs); the
  launcher's own output (a crash before logging starts): `launcher.out`
* QA: `agent_observatory/heads/qa/drive_overlay.py` (real-desktop XTEST
  driver; run QA tools from `agent_observatory/`), `bin/heads --selftest`
  (Linux: pure checks, no display needed; macOS: runs the INSTALLED app's own
  `--self-test`, so it needs a prior `bin/heads install`)
* tests: `agent_observatory/heads/tests/`, part of the Observatory suite (a
  bare `python3 -m pytest -q` from `agent_observatory/` runs them)

## Moved into the Observatory (2026-10-25)

Until 2026-10-25 this package was `desktop_head/` at the repo root. It ran from a copy that
`desktop_head/install/install.sh` made in `~/holo-head-station/`, so every code change needed a
reinstall and a restart. Twice that day a fix sat uninstalled while the old code kept running.
It is now `agent_observatory/heads/` and runs from the repo. The installer's copy step is gone
and `~/holo-head-station/` is retired (`bin/heads install --retire-legacy-copy` deletes it once
nothing runs from it). The XDG directories keep their old name, `desktop_head`
(`config.APP_ID`), so your settings, the timing journal and the single-instance lock stay where
they were. An old copy and the repo package therefore can never both hold the microphone. The
menu entry `holo-head-station.desktop`, the link handler and the X11 window class
(`desktop-head`) also keep their names; only what they run changed. The log file is now
`heads.log`. Logger names are `heads.*`.

## What works today (state as of this revision)

* Default launch: exactly **one** real animated head (LumenCore from the
  gallery `cli` assignment) over the live desktop, GPU WebKit, clean alpha.
* Grab handle (subtle circle, top-right): drag places the head anywhere in the
  work area; evasion suppressed while grabbing/over controls; position
  persists across restarts.
* Dodge/shoo preserved (approaching-cursor flee with cooldown; slow hover is
  ignored; the name label stays plain, no emoji); click-through everywhere else —
  verified on the real desktop with a window underneath.
* Two round voice buttons per head (channel + push-to-talk) + gear → Station;
  colored feedback states; second head checkbox in the handle's menu
  (default OFF).
* Native audio: GStreamer capture with selectable Pulse device (remembers the
  physical mic; unplugging ends the utterance honestly), VAD channel mode
  (silence-before-send), PTT, STT via the sidecar, Kokoro TTS with chunk +
  prefetch semantics, envelope-driven real mouth movement.
* Guarded sends with fail-closed Hermes approval; replies bound to the
  committed turn (ledger seq / prompt identity), 2-read settle, never a stale
  or foreign reply spoken; epoch cancellation on mute/switch/hide/exit.

## Station and microphone setup

The gear opens Station: typed input, per-session transcript, session selection,
voice/device settings, local backend/model choice and editable global shortcuts.
The local head supports the existing router and Lab; an unavailable explicit
model is refused. Autostart is opt-in.

Choose a real microphone in Station. A device named **Monitor of …** records
computer playback, not your voice; it is refused unless advanced TEST INPUT is
explicitly enabled. TEST INPUT is for controlled QA, not normal conversation.
Automatic picks, in order: a plugged-in microphone, line-in, a Bluetooth
headset's microphone, a virtual input (labelled as not physical); a speaker
monitor never. A Bluetooth headset in high-quality playback (A2DP) mode has no
microphone. When Automatic uses its microphone, your own 🎙/🎧 press opens a
call-style capture stream (`media.role=Communication`, as a browser call does)
and WirePlumber switches the headset to headset mode (HSP/HFP)
**only while you talk** — playback quality drops for that time — then back to
A2DP about 2 s after. The Station transcript says when this happens. The app
never calls a profile change itself and never changes the system default
input/output or PipeWire settings; nothing is changed permanently. To keep A2DP playback, plug
in a separate microphone (it is preferred automatically) or pick one in
Settings.

## Talking to your coding agent — operator runbook

**Turn listening on.** Press 🎧 on the head (or in Station) to open the voice
channel. The state reads **CHANNEL OPEN** and "listening — waiting for you to
speak". A quiet room is normal: it is not an error. The header chip says **Mic
listening**, then **Mic hearing you** while you talk. A real problem shows as a
yellow banner and a red head button with the cause: *No audio data from …*
(the device stopped delivering sound), *… is muted in the system*, or *… sends
pure silence* (usually a hardware mute switch). The warning clears by itself
once audio flows again. If the microphone is unplugged, listening stops, so
nothing else is ever recorded in its place. When it is back you are told, and
you press 🎧 again. Hold 🎙 for push-to-talk instead of the channel.

**Check the session.** *TALKING TO* (Conversation page) is the session you
talk to and hear. Only that session's replies are spoken. Changing it cancels
anything still pending for the old one.

**What gets spoken.** The reply to a message you send from Station (typed or
spoken), and to a message you type straight into that session's terminal
(Settings → Voice → *Speak replies to messages I type in the terminal*, on by
default). Machine or crew prompts are never spoken. Neither is a line the
terminal submitted with text from more than one writer, or anything from
before you selected the session. A fresh reply that is shown but not spoken
gets a line saying why. 🔊 **Listen** on any reply plays it on demand.

**Speaker: automatic or pinned.** Settings → *Speaker / headset*.
*Automatic* follows whatever the system default output is right now. Picking a
device pins it. If a pinned speaker disappears, nothing plays anywhere else. A
banner says it is not connected and offers **Use automatic speaker**. A reply
that could not play is held for 2 minutes and plays once the speaker is back
(reconnected, unmuted, or a new choice). A speaker that is muted or at 0 % is
reported the same way. If the sound server puts the stream on a different
device than the pinned one, or the speaker is muted, at any point during the
reply, the app stops it and says so instead of playing it there. **Speak test** plays a line and reports which device the sound
server actually used.

**A draft in the terminal.** If the terminal already holds text you typed but
did not send, a Station message is **not sent**. It is never joined to that
text. Your words stay in the message box and the chat says so. Submit or clear
the terminal draft, then press **Send** again. An image already attached in the
terminal composer counts as a draft too. Two more refusals ask you to act in
the terminal, because HologramChat never clears your terminal line itself:
*"the terminal's input box shows …"* (until the terminal service is next
restarted, it cannot tell your draft from Claude's grey suggestion): if it is
your draft, submit or clear it in the terminal. If it is only a suggestion,
press **Send anyway**. That sends once, and only if the box still shows exactly
that text. *"… took too long … send again"*: someone typed while the line was
being checked; nothing was sent.
*"the terminal line still holds … characters … no longer shows"* (the terminal
cleared its box itself): press Ctrl-U once in the terminal. Then send again.

**Interrupt.** While the head talks, just speak: it stops within about a
quarter second, and what you said is sent as your next message. Say **stop**
(or *wait*, *hold on* …) to stop the speech and the agent's current turn
without sending anything. **Stop** / **Abort** in Station still work. The app
ignores its own voice coming back through the microphone.

**Faster turns.** *Pause that ends a hands-free turn* is the longest wait
after you stop talking. With *Send as soon as I finish a sentence* on (the
default), a finished sentence is sent after about 0.7 s. A pause in the middle
of a sentence still waits the full pause.

**"The text arrived but there was no sound."** Look at the chat line under the
reply, the lane status and Settings → Voice → *Last spoken reply*. Each attempt
ends in exactly one outcome for its turn:

| outcome | meaning | do this |
|---|---|---|
| not spoken automatically: … | the reply was not to your message (machine prompt, mixed line, follow off) | press 🔊 Listen if you want it |
| output unavailable / muted | the speaker is gone, muted or at 0 % | reconnect / unmute, or **Use automatic speaker**; the reply plays when it is back |
| the voice could not be made | the voice service failed (it is named) | check the Voice chip; Listen retries |
| silence | the voice engine returned silent audio | report it; try another voice/engine |
| playback failed | the sound server refused or moved the stream | check the speaker; Speak test |
| played on X | the sound server played it to X | if you heard nothing, X is not where you are listening: check the headset/volume, or pick it explicitly |

"Played" is the sound server's report, not proof that you heard it.
Timings are in `~/.local/state/desktop_head/timing/round_trips.jsonl`
(`speech_outcome`, `output_route`, `first_sink_played` per turn).

There is no browser rollback any more: the browser HologramChat (`/talk?mode=web`)
was retired on 2026-10-30 — `/talk` is this app's activation/setup/status page, and
web Settings writes the same saved speech settings the Station shows.

## Rollback

To go back to a previous revision of the heads, check out that revision and run
`agent_observatory/bin/heads restart`. There is no installed copy to roll back.
A revision from before the move (`desktop_head/` at the repo root) is started
with `PYTHONPATH=<checkout> /usr/bin/python3 -m desktop_head`.

The legacy dragon pet is no longer a rollback (operator ruling, 2026-10-25).

# HologramChat desktop — architecture

One process (`agent_observatory/bin/heads` → `/usr/bin/python3 -P -m heads`,
GTK3 + WebKit2GTK 4.1 + GStreamer), run straight from the repo, owns everything:
both heads, the microphone, playback, global hotkeys and the single-instance
socket. The Observatory stays the brain (panes, transcripts, guarded sends),
reached only through its heads API `/api/heads/…`
([../docs/heads_api.md](../docs/heads_api.md)); the desktop app is the voice
and the face. Contracts and probe evidence: [DESIGN.md](DESIGN.md).
Launch/restart/rollback: [README.md](README.md).

## Process and presentations

```
                 hologramchat://station|heads?nonce=…      second launch / --station / --heads
   Observatory tab ───────────► xdg-open ───► launcher ─────────────┐
   (hologramchat_tab.js)                                             │ ipc.send_request
                                                                     ▼
 ┌──────────────────────────────── heads process ──────────────────────────────────────┐
 │  app.py  ── parse intent, take instance lock, start ControlServer (ipc.py, 0600) ── │
 │     │                                                                               │
 │     ▼                                                                               │
 │  StationController (controller.py)  ── THE one state owner ──────────────────────┐  │
 │     mode = heads | station   lanes{cli, local_llm}   presentation.json (nonce)    │  │
 │     │                │                       │                                    │  │
 │     │ head mode      │ station mode          │ owns                               │  │
 │     ▼                ▼                       ▼                                    │  │
 │  HeadOverlay ×2   StationWindow           AudioEngine (audio.py) ◄─ devices.py    │  │
 │  (overlay.py)     (station.py)            VoiceFlow + ReplyPoller (voice_loop.py) │  │
 │  transparent      ├─ header: tabs, Heads  HotkeyManager (hotkeys.py)              │  │
 │  floaters         │  switch, Template ▾,  LaneTranscript ×2 (transcript.py)       │  │
 │                   │  BG ▾, 📥 Image,      TalkClient (session.py) ─► /api/heads   │  │
 │                   │  chips, ＋Spawn ▾,     local backends (backends.py) ─► router  │  │
 │                   │  Mute, Back, Quit                                             │  │
 │                   ├─ Conversation:                                                │  │
 │                   │   LanePanel ×2 (station_lane.py)                              │  │
 │                   │     StationHead (station_head.py, locked, round controls)     │  │
 │                   │     ChatView (station_chat.py, WebKit chat, template class)  │  │
 │                   └─ Settings: masonry cards (station_widgets.py)                 │  │
 │                                                                                   │  │
 │  exactly ONE presentation is mapped: floaters XOR Station ───────────────────────┘  │
 └─────────────────────────────────────────────────────────────────────────────────────┘
```

## Modules

```
 entry / process        app.py ........... intents, instance lock, start-up order
                        ipc.py ........... hologramchat:// parser, 0600 control socket
                        autostart.py ..... desktop entries, URL handler, opt-in autostart
                        config.py ........ atomic JSON config (XDG), defaults, migration,
                                           custom background store (backgrounds/)

 state                  controller.py .... StationController: modes, lanes, sessions, quit
                        transcript.py .... LaneTranscript: the conversation model per lane
                        timing.py ........ round-trip timing journal

 talking to the world   session.py ....... TalkClient: panes, guarded send, replies, spawn,
                                           Lab ping / local spawn / Thinking
                        backends.py ...... local model route (installed router or Lab)
                        voice_loop.py .... send & speak policy, reply polling

 audio                  audio.py ......... capture (pulsesrc), playback, VAD, mouth level,
                                           Bluetooth-headset wake (see below)
                        devices.py ....... source classification + the Automatic policy

 views                  head_controls.py . avatar bridge + round 🎧/🎙/⚙ controls (shared)
                        overlay.py ....... floating head window, size scale (50/100/150 %)
                        motion.py, screens.py  geometry + work areas for floaters
                        station.py ....... StationWindow: header, pages, settings, refresh
                        station_lane.py .. one lane column (head, state, target bar, chat)
                        station_chat.py .. chat page: markdown, bubbles, Copy/Listen
                        station_head.py .. locked head + Station CSS (base look)
                        station_widgets.py small GTK helpers (cards, fields, columns)
                        themes.py ........ chat templates + backgrounds (pure data and CSS
                                           builders: no GTK, no file writes)

 checks                 selftest.py, tests/ (pytest), qa/ (live drivers, stub, Xvfb tools)
```

Dependencies: `controller.py` creates the views (lazy imports of `overlay` and
`station`) and owns the services. The services never import a view or the
controller: `audio.py` → `devices`, `timing`; `voice_loop.py` → `session`,
`backends`, `timing`; `session.py`, `transcript.py`, `devices.py`,
`config.py`, `backends.py` and `themes.py` import nothing from the package
(and `themes.py` / `devices.py` no GTK), so they are testable without a display.

## Microphone: Automatic policy (devices.choose_input)

```
 explicit pick in Settings? ── yes ──► that source (a monitor only with TEST opt-in)
        │ no (Automatic)
        ▼
 system default is a plugged-in mic / line-in? ──► use it
        ▼
 any plugged-in microphone, then line-in ─────────► use it
        ▼
 Bluetooth headset = default sink, in playback-only (A2DP) mode
        └─► "headset microphone (turns on while you talk)":
            on 🎙/🎧 a media.role=Communication stream → fakesink makes
            WirePlumber switch it to HSP/HFP (as for a browser call); capture
            opens ONLY on bluez_input.<addr>; WirePlumber restores A2DP after
        ▼
 connected virtual input (labelled "not a physical microphone") ─► use it
        ▼
 refuse with a plug-in hint  ── a speaker monitor / loopback is never used
```

## Appearance

```
 header: [Template ▾] [BG ▾] [📥 Image]        Settings → Appearance (same three, longer labels)
        │ changed            │ chosen file (Gtk.FileChooserNative, png/jpg/jpeg/webp)
        │                    ▼
        │       config.store_custom_background(src)   tmp + os.replace →
        │         ${XDG_CONFIG_HOME:-~/.config}/desktop_head/backgrounds/custom_bg.<ext>
        │         cfg.ui.custom_background = that path, cfg.ui.background = "custom"
        ▼                    ▼
 StationWindow._set_appearance ──► cfg.ui.theme / cfg.ui.background, cfg.save()
        ▼
 StationWindow.apply_appearance
        ├─► station_head.install_station_css(theme, background, custom_background)
        │      themes.scene_css(background, ASSET_DIR, custom)  veil + url("file://…"),
        │                                                       veil alone if the file is gone
        │      + base Station CSS (TOKENS)
        │      + themes.theme_css(theme)   overrides BOTH lanes (.hc-… and .hc-lane-local .hc-…)
        ├─► ChatView.set_theme(theme)      body class theme-<key> in both lanes' pages
        │      (station_chat.PAGE: body.theme-<key>, body.lane-local.theme-<key>)
        └─► _sync_appearance_combos()      header + Settings combos show the saved keys
                                           (_syncing_appearance guard: no feedback loop)

 templates:    bridge (default) · solar · glacier · orchid · citadel · sanctum
 backgrounds:  bridge (default) · sanctum · glacier · orchid · citadel · custom
 legacy keys:  quantum→bridge, console→citadel, aether→glacier;
               command_center→bridge, deep_space→glacier, plain→citadel
 storage:      built-in images in heads/assets/ (git, read-only at runtime);
               uploads only under the XDG config dir, never heads/assets/
```

Theme and background names describe the look. Orchid uses a gradient without an image.

### How to add a chat template or a background

Template `crimson`:
1. `themes.THEMES["crimson"] = {"label": "Crimson", "full_label": "Crimson (…)"}`.
2. `themes._PALETTES["crimson"]`: acc, acc2, rgb, card, line, bar, bar_line, dock,
   radius, header, header_line. `_TEMPLATE_GTK` turns it into GTK CSS for both
   lanes; template-only extras go in `_EXTRA_GTK`.
3. `station_chat.PAGE`: a `body.theme-crimson, body.lane-local.theme-crimson { --acc:…;
   --acc2:…; --acc-dim:…; --card:…; --line:…; }` block.
4. `test_every_template_styles_both_lanes` checks all three automatically; add the key
   to `TEMPLATES` in `tests/test_presentation_modes.py`.

Background `nebula`:
1. Put the image in `heads/assets/` (e.g. `bg_nebula.png`).
2. `themes.BACKGROUNDS["nebula"] = {"label": "Nebula", "full_label": "Nebula (…)",
   "image": "bg_nebula.png", "veil": "<css gradient>"}`.
3. Add the key to the background set in `test_template_and_background_catalog_and_legacy_keys`;
   `test_builtin_backgrounds_ship_and_resolve` then checks the file is there.

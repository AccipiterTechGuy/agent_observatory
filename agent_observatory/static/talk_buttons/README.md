# talk_buttons — custom voice-control button icons (/talk)

Generated art (Grok, 2026-07-04) from Claude-written prompts; filed like
`static/section_icons/`: squared 512×512 PNG derivatives + untouched originals
in `_source/`. Wired in `app.css` as `.tb-ico` round-masked spans replacing the
emoji prefixes on the Hold-to-talk / Voice-channel buttons in BOTH /talk lanes.

| File | Button | Art |
|---|---|---|
| `hold_to_talk.png` | 🎤→ `#talk-mic` / `#local-mic` ("Hold to talk") | neon cyan retro mic in a glowing ring |
| `voice_channel.png` | 🎙️→ `#talk-mic-toggle` / `#local-mic-toggle` ("Voice channel") | circular waveform burst, open-channel |
| `_source/*_source.jpg` | — | original portrait generations (center-cropped square for the derivatives) |

Regenerate derivatives: center-crop the source square around the emblem, LANCZOS → 512².

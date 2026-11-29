# Custom Voices — the one home for voice samples (and, later, fine-tuned voices)

Every custom voice the avatars can speak with lives HERE, one folder per voice — the raw
delivery, the cleaned seed, and its paper trail. Heads never own the source material: a head
gets a CONVERTED COPY installed as `head_animator/heads/<slug>/voice/ref.wav`, and this folder
stays the source of truth you can re-install from at any time.

```
Custom Voices/
├── README.md                     <- this file (committed)
├── samples/                      <- one folder per VOICE (not per head)
│   └── <voice-name>/                e.g. example-voice
│       ├── raw/                     the original delivery, UNTOUCHED (mp3/wav/anything)
│       ├── seed.wav                 the cleaned clip: 24 kHz mono PCM16, 10-20 s, loudnorm
│       └── SOURCE.txt               provenance: where it came from, license, date, notes
└── finetuned/                    <- future: per-voice fine-tuned models / LoRA adapters
    └── <voice-name>/                (gated work — see the TTS fine-tune pilot card)
```

## The flow

1. Drop the delivery (any format) into `samples/<voice-name>/raw/`.
2. Clean it to the contract (skip if the delivery is already a clean 10-20 s clip):
   `ffmpeg -i raw/<file> -ss <start> -t 15 -ar 24000 -ac 1 -af "loudnorm=I=-18:TP=-2" seed.wav`
3. Write `SOURCE.txt` — one voice with no provenance is one lawsuit / one mystery later.
4. Install it on a head (converts + validates + records provenance on the head side too):
   `~/.venvs/chatterbox-tts/bin/python head_animator/tts/voice_tool.py install --head <slug> --from "Custom Voices/samples/<voice-name>/seed.wav"`
5. The Settings page voice list picks the head up automatically while the Chatterbox
   server is running (`head_animator/tts/start.sh`).

## Rules

- Keep clips and their provenance together under the ignored `samples/` directory.
- Seeds: 10-20 s of clean, single-speaker English speech beats length — variety of tone
  helps, background noise/music hurts every generation cloned from it.
- One voice can serve many heads; install it onto each head you want speaking with it.
- Keep fine-tuned models, recipes, and provenance together under the ignored `finetuned/` directory.

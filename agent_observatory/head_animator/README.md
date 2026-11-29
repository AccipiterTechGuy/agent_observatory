# head_animator — LumenCore talking 3D avatar

Lives in `agent_observatory/head_animator/`. The clean avatar build: one standalone HTML page
that loads a LumenCore head and reflects agent state. Nothing else — the old jaw-rig / viewer
pipeline + the source Meshy gens live in the `/home/user/prototype_head_mesh/` archive.

## Layout
```
head_animator/   (in agent_observatory/)
├── lumencore_avatar.html   # THE avatar — standalone 9-state shell, auto-loads the head
├── patch_avatar.py         # re-skin a fresh "Talking 3D Model" export → LumenCore (name + auto-load)
├── heads.py                # CLI: scaffold / list per-head folders
├── heads/
│   └── lumencore/          # model.glb (talking head) + sleeping.glb (long_idle) + head.json
│       └── voice/ref.wav   # the head's VOICE — a 10-20s clip Chatterbox clones (gitignored)
├── tts/                    # the VOICE stage: text → 24 kHz mono WAV (see tts/README.md)
├── docs/                   # TTS_ZERO_SHOT_EVAL.md — the honest Original-vs-Turbo numbers
└── README.md
```

## Voice
Each head can speak in its own cloned voice. The pipeline is
`text → tts/ (Chatterbox) → 24 kHz mono WAV → Rhubarb → these morph targets`:
```bash
bash tts/start.sh                                    # server on 127.0.0.1:8095
python tts/client.py --head lumencore --text "All systems nominal." --out /tmp/a.wav --rhubarb
```
Full install/API/voice-seed instructions: **[tts/README.md](tts/README.md)**. Whether zero-shot
is good enough (and which model for which use): **[docs/TTS_ZERO_SHOT_EVAL.md](docs/TTS_ZERO_SHOT_EVAL.md)**.

## Run
```bash
cd agent_observatory/head_animator && python3 -m http.server 8099
# → http://localhost:8099/lumencore_avatar.html
#   ?name=Nova    renames the avatar on the fly
#   ?head=<slug>  loads a different head folder
```
The page **auto-fetches** `heads/lumencore/{model,sleeping}.glb` on open — no manual load.

## Heads
Each head = `heads/<slug>/{model.glb, sleeping.glb, head.json}`. The avatar loads `model.glb`
as the talking head and `sleeping.glb` for the **long_idle** ("Sleeping") state.

Optional `head.json` key `"mouth": {"close": 0.75}` sets how far the jaw closes at rest for
this head (0–2, default 0.5). SageNode uses 0.6 to seal. LumenCore uses the default. A missing
or invalid value keeps the default. To tune a new head, sweep values in the mouth lab
(`sandbox/mouth_crack_lab`, `shell_lab/sweep.html`) and pick the lowest that hides the teeth.
`"smile": 0..2` (default 1) sets how far the mouth corners lift for a closed-mouth smile.
It applies when the page receives a `holo-phase` message with the value `finished`.
`"chin": 0..1` (default 1) sets how much of that closing motion reaches the chin. At 1 the
whole lower jaw turns up as one piece, which shortens the face and bends a rigid chin plate
or jawline panels. At 0 only the lower lip rises and the chin keeps its sculpted shape.
```bash
python3 heads.py create sage     # → heads/sage/ ; then drop model.glb + sleeping.glb in
python3 heads.py list
```

## Re-skinning a new export
When you get a fresh "Talking 3D Model" export, re-apply the LumenCore config in one step:
```bash
python3 patch_avatar.py "<export>.html" LumenCore lumencore_avatar.html
```
This injects the name (`?name=` aware) **and** the head auto-loader, so the result works on open.

## Notes
- The avatar is a standalone HTML — no build step, no external deps.
- The jaw-rig "moving mouth" pipeline + the source Meshy gens stay in the
  `/home/user/prototype_head_mesh/` archive (pull them back if you ever want that path).

## e. Verdict

| criterion | Original (0.5B) | Turbo (350M) | winner |
|---|---|---|---|
| Intelligibility, normal lines | 0.0% WER | 0.4% WER | tie (both effectively perfect) |
| Intelligibility, all 50 | 2.0% WER | 0.8% WER | **Turbo** |
| Short interjections | **70% gibberish** | 10% gibberish | **Turbo, decisively** |
| Voice consistency (gen-to-gen) | 0.905 mean, 0.764 worst, σ 0.026 | 0.919 mean, 0.833 worst, σ 0.020 | **Turbo** |
| Fidelity to the reference voice | 0.890 | 0.883 | tie |
| Trailing noise | 0/50 | 1/50 | tie (a non-issue) |
| Long text, up to ~500 chars | holds (2.3% WER) | holds (2.3% WER) | tie |
| Long text, 700–900 chars | degrades gracefully (2.0% → 14.2%) | **collapses (25% → 54%)** | **Original** |
| Speed (median, normal line) | 2.26s, RTF 1.27 | **1.08s, RTF 2.51** | **Turbo** |
| VRAM (peak during generation) | 7030 MiB | 6765 MiB | tie |
| Expressiveness / naturalness | `exaggeration` + `cfg_weight` knobs | no equivalent knobs | **NOT MEASURED — see below** |

### Recommendation

**Use Turbo for the live loop, and for essentially everything else too.** It is twice as fast
(RTF 2.5 — comfortably realtime for a talking head), it is *more* intelligible overall, its voice
is *more* stable between takes, and it is the only one of the two that can say "Oh!" without
producing a word that does not exist.

**Keep Original for two narrow jobs:**

1. **Unchunked passages over ~500 characters.** Turbo falls off a cliff between 500 and 700
   chars (25% WER, and only two-thirds of the text actually gets spoken); Original is still
   usable at 700. In practice, prefer `"chunk": true` on Turbo over reaching for Original —
   chunking splits on sentence boundaries and sidesteps the cliff entirely.
2. **Expressive hero lines** — *provisionally*, and this is the one recommendation in this
   document that is **not backed by a number here** (see the honesty note).

### Two things the card assumed that the measurements contradict

- **"Short-interjection gibberish" is an ORIGINAL problem, not a general Chatterbox one.**
  Original returned `Oh!` → *"Muga."*, `Yeah.` → *"A giga quilo."*, `Sure.` → *"Voodoo."* —
  7 of 10 interjections came back as invented words. Turbo got 9 of 10 right. If the avatar is
  going to make short conversational noises (and it is), that alone settles the model choice.
- **Turbo's "350-char hallucination limit" is too pessimistic.** Measured, Turbo is clean
  through **500** characters (2.3% WER) and only collapses between 500 and 700. The server still
  warns past 350 (the documented figure, and a safe place to warn), but the real cliff is ~500–700.

### Does zero-shot look good enough that the fine-tune pilot stays PARKED?

**Yes — the fine-tune pilot stays parked.** On the numbers above, zero-shot Turbo is already
good enough for the talking-avatar pipeline: near-perfect intelligibility on the lines the avatar
will actually speak (0.4% WER), a voice that holds together across 100 consecutive generations
(0.92 gen-to-gen similarity, worst case 0.83 — recognisably the same speaker every time), no
trailing-noise problem, faster than realtime, and it fits on the shared GPU next to the live
services. Nothing here is a quality ceiling that training would have to break through.

**But this verdict has an expiry date, and two honest holes in it:**

1. **The seed is a stand-in.** Every number above was produced by cloning a public-domain
   LibriVox audiobook narrator — a clean, neutral, well-recorded voice, which is close to the
   *best case* for zero-shot cloning. The real ElevenLabs Voice Design seeds do not exist yet and
   will be more stylised. **Re-run this eval when the first real seed lands** (`run_eval.py
   --all` — it is one command and about 25 minutes). The number to watch is *sim to ref*: if it
   falls much below ~0.88 on a real character seed, the voice is not being captured and the
   fine-tune question genuinely reopens.
2. **Naturalness was not measured, and cannot be measured this way.** WER says the words are
   intelligible; it says nothing about whether the delivery sounds like a *character* rather than
   a narrator reading a line. That needs a human listening to A/B samples, which no script in
   this card can do. Original's `exaggeration` / `cfg_weight` knobs exist precisely for that and
   have no Turbo equivalent — so the "Original for expressive hero lines" recommendation above is
   a hypothesis, not a finding. **If anyone ever claims Original sounds better, make them prove
   it with a listening test; the objective numbers do not support it.**

### What to do with this

- Default every head to Turbo: `heads/<slug>/voice/voice.json` → `{"model": "turbo"}`.
- Turn on `"chunk": true` for anything longer than a couple of sentences.
- Set `"seed"` when a line has to be reproducible (an intro, a canned greeting); leave it unset
  for live dialogue, where a little take-to-take variation reads as human rather than robotic.

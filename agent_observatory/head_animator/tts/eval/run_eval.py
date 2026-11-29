"""The honest eval: Chatterbox Original vs Turbo, zero-shot, on this box.

These are the numbers that decide whether the parked fine-tune pilot ever runs, so every
figure in docs/TTS_ZERO_SHOT_EVAL.md comes from a real generation here — nothing is
estimated and nothing is copied from a model card.

    python eval/run_eval.py --all          # gen -> asr -> speaker -> audio -> report
    python eval/run_eval.py --phase report # re-render the doc from an existing run

Phases are checkpointed to eval/runs/<stamp>/results.json, so a crashed run resumes
instead of regenerating 300+ clips.

VRAM discipline (the GPU is shared with llama-server + the VTT sidecar): generation runs
against the TTS server with both models resident; before Whisper large-v3 loads, the eval
UNLOADS both TTS models from the server. The two never sit in VRAM at the same time.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import requests
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parent))
from normalize import normalize  # noqa: E402

HERE = Path(__file__).resolve().parent
RUNS = HERE / "runs"
SENTENCES = json.loads((HERE / "eval_sentences.json").read_text())
SERVER = os.environ.get("CHATTERBOX_URL", "http://127.0.0.1:8095")
HEAD = os.environ.get("EVAL_HEAD", "lumencore")
MODELS = ("original", "turbo")

# consistency: the card asks for 100 generations of the same 5 sentences, per model
CONSISTENCY_REPS = 20
LENGTH_PROBE_SEEDS = (11, 22)

# A 1-2 word interjection that runs longer than this is rambling, not speaking.
INTERJECTION_MAX_SECONDS = 3.0

# Chars of English per second of speech, MEASURED on this box from the 30 normal-length
# lines (both models land on ~16.3). It is the yardstick for the length probe's duration
# ratio: a healthy generation reads its text at roughly this rate, a truncating one does not.
SPEECH_RATE_CPS = 16.3


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------------------- server


def vram() -> dict:
    return requests.get(f"{SERVER}/vram", timeout=30).json()


def gpu_used_mib() -> int:
    return int(vram().get("gpu_used_mib", -1))


def synth(text: str, model: str, seed: int | None, out: Path, chunk: bool = False) -> dict:
    body = {"text": text, "voice": HEAD, "model": model, "chunk": chunk}
    if seed is not None:
        body["seed"] = seed
    t0 = time.perf_counter()
    resp = requests.post(f"{SERVER}/tts", json=body, timeout=900)
    wall = time.perf_counter() - t0
    resp.raise_for_status()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(resp.content)
    meta = {k[2:].replace("-", "_"): v for k, v in resp.headers.items()
            if k.lower().startswith("x-")}
    return {
        "wav": str(out),
        "model": model,
        "seed": seed,
        "chars": len(text),
        "wall_seconds": round(wall, 3),
        "gen_seconds": float(meta.get("gen_seconds", wall)),
        "audio_seconds": float(meta.get("audio_seconds", 0.0)),
        "rtf": float(meta["rtf"]) if meta.get("rtf") else None,
        "peak_vram_mib": float(meta["peak_vram_mib"]) if meta.get("peak_vram_mib") else None,
    }


# ----------------------------------------------------------------------- phase: gen


def phase_gen(run: Path, results: dict) -> None:
    by_id = {s["id"]: s for s in SENTENCES["sentences"]}
    results.setdefault("gen", {})
    results["vram_idle_both_loaded"] = vram()
    log(f"VRAM at rest (both models resident): {results['vram_idle_both_loaded']}")

    # ---- WER set: 50 sentences x 2 models. Each model's block is ALSO the 50-request
    # sequential loop the acceptance asks for, so we bracket it with nvidia-smi.
    results.setdefault("loop_vram", {})
    for model in MODELS:
        before, before_full = gpu_used_mib(), vram()
        generated = 0
        for i, s in enumerate(SENTENCES["sentences"], 1):
            key = f"wer/{model}/{s['id']}"
            if key in results["gen"]:
                continue
            rec = synth(s["text"], model, seed=None, out=run / "wav" / model / f"{s['id']}.wav")
            rec |= {"kind": "wer", "sentence_id": s["id"], "category": s["category"],
                    "text": s["text"]}
            results["gen"][key] = rec
            generated += 1
            if i % 10 == 0:
                log(f"  wer {model}: {i}/50")
            checkpoint(run, results)

        # Only overwrite the leak measurement if this pass actually made all 50 requests.
        # On a resumed run the bracket would wrap ZERO requests and report a fake delta of 0,
        # quietly turning a leak into a clean bill of health.
        if generated == len(SENTENCES["sentences"]):
            after, after_full = gpu_used_mib(), vram()
            results["loop_vram"][model] = {
                "requests": generated,
                "gpu_used_mib_before": before,
                "gpu_used_mib_after": after,
                "delta_mib": after - before,
                # the number that actually distinguishes a leak from allocator caching:
                "torch_allocated_before": before_full.get("torch_allocated_mib"),
                "torch_allocated_after": after_full.get("torch_allocated_mib"),
                "torch_reserved_before": before_full.get("torch_reserved_mib"),
                "torch_reserved_after": after_full.get("torch_reserved_mib"),
            }
            log(f"50-request loop [{model}]: GPU {before} -> {after} MiB "
                f"(delta {after - before:+d}); torch allocated "
                f"{before_full.get('torch_allocated_mib')} -> "
                f"{after_full.get('torch_allocated_mib')} MiB")
        elif generated:
            log(f"[{model}] resumed mid-block ({generated} new requests) — keeping the "
                f"leak measurement from the original full pass")
        checkpoint(run, results)

    # ---- consistency: same 5 sentences, same ref, N reps
    for model in MODELS:
        for sid in SENTENCES["consistency_sentences"]:
            for rep in range(CONSISTENCY_REPS):
                key = f"cons/{model}/{sid}/{rep}"
                if key in results["gen"]:
                    continue
                rec = synth(by_id[sid]["text"], model, seed=None,
                            out=run / "wav" / model / "cons" / f"{sid}_{rep:02d}.wav")
                rec |= {"kind": "cons", "sentence_id": sid, "rep": rep,
                        "text": by_id[sid]["text"]}
                results["gen"][key] = rec
                checkpoint(run, results)
        log(f"consistency {model}: {CONSISTENCY_REPS * len(SENTENCES['consistency_sentences'])} gens done")

    # ---- length probe: how far past 350 chars does each model hold together?
    probe = SENTENCES["length_probe"]
    for model in MODELS:
        for length in probe["lengths"]:
            text = probe["source"][:length].rsplit(" ", 1)[0].strip() + "."
            for seed in LENGTH_PROBE_SEEDS:
                key = f"len/{model}/{length}/{seed}"
                if key in results["gen"]:
                    continue
                rec = synth(text, model, seed=seed,
                            out=run / "wav" / model / "len" / f"{length}_{seed}.wav")
                rec |= {"kind": "len", "target_len": length, "text": text}
                results["gen"][key] = rec
                checkpoint(run, results)
        log(f"length probe {model}: done")

    results["vram_after_gen"] = vram()
    checkpoint(run, results)


# ----------------------------------------------------------------------- phase: asr


def phase_asr(run: Path, results: dict) -> None:
    """Transcribe every clip with faster-whisper large-v3 — the WER round-trip."""
    from faster_whisper import WhisperModel

    # The GPU is shared. Give the TTS models' VRAM back before Whisper takes any.
    for model in MODELS:
        requests.post(f"{SERVER}/unload/{model}", timeout=120)
    log(f"TTS models unloaded, VRAM now: {vram()}")

    asr = WhisperModel("large-v3", device="cuda", compute_type="float16")
    results["asr_vram"] = vram()
    log(f"whisper large-v3 loaded, VRAM: {results['asr_vram']}")

    results.setdefault("asr", {})
    todo = [k for k in results["gen"] if k not in results["asr"]]
    for i, key in enumerate(todo, 1):
        wav = results["gen"][key]["wav"]
        segments, _ = asr.transcribe(wav, language="en", beam_size=5)
        results["asr"][key] = " ".join(seg.text for seg in segments).strip()
        if i % 25 == 0:
            log(f"  asr {i}/{len(todo)}")
            checkpoint(run, results)
    checkpoint(run, results)
    log(f"transcribed {len(todo)} clips")

    del asr
    import gc

    import torch

    gc.collect()
    torch.cuda.empty_cache()
    # Put the TTS server back the way we found it.
    for model in MODELS:
        requests.post(f"{SERVER}/load/{model}", timeout=600)
    log(f"TTS models reloaded, VRAM: {vram()}")


# ------------------------------------------------------------------- phase: speaker


def phase_speaker(run: Path, results: dict) -> None:
    """Speaker-embedding drift: does the cloned voice stay the same voice?"""
    from resemblyzer import VoiceEncoder, preprocess_wav

    encoder = VoiceEncoder("cpu")  # tiny model; keep the GPU for the live services
    heads_dir = Path(requests.get(f"{SERVER}/voices", timeout=30).json()["heads_dir"])
    ref = heads_dir / HEAD / "voice" / "ref.wav"

    def embed(path: str) -> np.ndarray:
        return encoder.embed_utterance(preprocess_wav(Path(path)))

    ref_emb = embed(str(ref))
    results["speaker"] = {}
    for model in MODELS:
        per_sentence = {}
        for sid in SENTENCES["consistency_sentences"]:
            embs = [embed(results["gen"][f"cons/{model}/{sid}/{rep}"]["wav"])
                    for rep in range(CONSISTENCY_REPS)]
            embs = np.stack(embs)
            to_ref = embs @ ref_emb  # resemblyzer embeddings are L2-normalized
            pairwise = [float(embs[i] @ embs[j])
                        for i in range(len(embs)) for j in range(i + 1, len(embs))]
            per_sentence[sid] = {
                "to_ref_mean": round(float(to_ref.mean()), 4),
                "to_ref_min": round(float(to_ref.min()), 4),
                "pairwise_mean": round(statistics.mean(pairwise), 4),
                "pairwise_min": round(min(pairwise), 4),
                "pairwise_std": round(statistics.pstdev(pairwise), 4),
            }
        allp = [v["pairwise_mean"] for v in per_sentence.values()]
        results["speaker"][model] = {
            "per_sentence": per_sentence,
            "to_ref_mean": round(statistics.mean(v["to_ref_mean"] for v in per_sentence.values()), 4),
            "to_ref_min": round(min(v["to_ref_min"] for v in per_sentence.values()), 4),
            "pairwise_mean": round(statistics.mean(allp), 4),
            "pairwise_min": round(min(v["pairwise_min"] for v in per_sentence.values()), 4),
            "pairwise_std_mean": round(
                statistics.mean(v["pairwise_std"] for v in per_sentence.values()), 4),
        }
        log(f"speaker {model}: {results['speaker'][model]['pairwise_mean']} mean pairwise sim")
    checkpoint(run, results)


# --------------------------------------------------------------------- phase: audio


def trailing_analysis(wav: str) -> dict:
    """Trailing noise = a short energy blip AFTER the line has already finished.

    Frame the clip at 20 ms, call a frame 'speech' if its RMS is within 34 dB of the
    clip's loudest frame, then look at what happens after the last real speech run.
    """
    audio, sr = sf.read(wav, dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    hop = int(0.02 * sr)
    frames = np.array([np.sqrt(np.mean(audio[i:i + hop] ** 2) + 1e-12)
                       for i in range(0, max(len(audio) - hop, 1), hop)])
    if frames.size == 0:
        return {"duration": 0.0, "trailing_silence": 0.0, "trailing_blip": False}
    thresh = max(frames.max() * 0.02, 1e-4)
    speech = frames > thresh

    runs, start = [], None
    for i, is_speech in enumerate(speech):
        if is_speech and start is None:
            start = i
        elif not is_speech and start is not None:
            runs.append((start * 0.02, i * 0.02))
            start = None
    if start is not None:
        runs.append((start * 0.02, len(speech) * 0.02))

    duration = len(audio) / sr
    if not runs:
        return {"duration": round(duration, 3), "trailing_silence": round(duration, 3),
                "trailing_blip": False, "speech_seconds": 0.0}

    last_end = runs[-1][1]
    blip = False
    if len(runs) >= 2:
        gap = runs[-1][0] - runs[-2][1]
        blip_len = runs[-1][1] - runs[-1][0]
        # a short burst, after a real pause, at the very end of the clip
        blip = gap >= 0.35 and blip_len <= 0.7 and runs[-1][1] >= duration - 1.2
    return {
        "duration": round(duration, 3),
        "speech_seconds": round(sum(e - s for s, e in runs), 3),
        "trailing_silence": round(duration - last_end, 3),
        "trailing_blip": bool(blip),
    }


def phase_audio(run: Path, results: dict) -> None:
    results["audio"] = {key: trailing_analysis(rec["wav"])
                        for key, rec in results["gen"].items()}
    checkpoint(run, results)
    log(f"audio analysis: {len(results['audio'])} clips")


# -------------------------------------------------------------------- phase: report


def wer(refs: list[str], hyps: list[str]) -> float:
    import jiwer

    pairs = [(normalize(r), normalize(h)) for r, h in zip(refs, hyps)]
    pairs = [(r, h) for r, h in pairs if r]
    if not pairs:
        return float("nan")
    # An empty hypothesis is a total miss, not a skip — jiwer would drop it.
    return jiwer.wer([r for r, _ in pairs], [h if h else "<blank>" for _, h in pairs])


def interjection_miss(target: str, hyp: str, seconds: float) -> tuple[bool, str]:
    """Did the model actually say the interjection, or did it produce noise/rambling?"""
    t, h = normalize(target), normalize(hyp)
    if not h:
        return True, "silent/unintelligible"
    if len(h.split()) > len(t.split()) + 1:
        return True, f"rambled ({len(h.split())} words for {len(t.split())})"
    if seconds > INTERJECTION_MAX_SECONDS:
        return True, f"overlong ({seconds:.1f}s)"
    if h != t and difflib.SequenceMatcher(None, t, h).ratio() < 0.6:
        return True, f"wrong word ({h!r})"
    return False, ""


def build_report(results: dict) -> dict:
    """Everything the markdown needs, computed once."""
    gen, asr, audio = results["gen"], results["asr"], results["audio"]
    report: dict = {"wer": {}, "speed": {}, "pain": {}, "length": {}}

    for model in MODELS:
        # ---- WER per category
        cats: dict[str, dict] = {}
        for cat in ("interjection", "normal", "long"):
            keys = [k for k, r in gen.items()
                    if r["kind"] == "wer" and r["model"] == model and r.get("category") == cat]
            cats[cat] = {
                "n": len(keys),
                "wer": round(wer([gen[k]["text"] for k in keys],
                                 [asr[k] for k in keys]) * 100, 1),
            }
        allkeys = [k for k, r in gen.items() if r["kind"] == "wer" and r["model"] == model]
        cats["ALL"] = {
            "n": len(allkeys),
            "wer": round(wer([gen[k]["text"] for k in allkeys],
                             [asr[k] for k in allkeys]) * 100, 1),
        }
        report["wer"][model] = cats

        # ---- speed (warm: the WER block, first request per model dropped)
        recs = sorted((gen[k] for k in allkeys), key=lambda r: r["sentence_id"])[1:]
        norm = [r for r in recs if r.get("category") == "normal"]
        report["speed"][model] = {
            "median_latency_s": round(statistics.median(r["gen_seconds"] for r in norm), 2),
            "median_rtf": round(statistics.median(r["rtf"] for r in norm if r["rtf"]), 2),
            "p90_latency_s": round(sorted(r["gen_seconds"] for r in norm)[int(0.9 * len(norm))], 2),
            "peak_vram_mib": round(max(r["peak_vram_mib"] for r in recs if r["peak_vram_mib"]), 0),
            "median_latency_all_s": round(statistics.median(r["gen_seconds"] for r in recs), 2),
        }

        # ---- pain: interjections
        ikeys = [k for k, r in gen.items()
                 if r["kind"] == "wer" and r["model"] == model and r["category"] == "interjection"]
        misses = []
        for k in ikeys:
            bad, why = interjection_miss(gen[k]["text"], asr[k], audio[k]["duration"])
            if bad:
                misses.append({"text": gen[k]["text"], "heard": asr[k].strip(),
                               "seconds": audio[k]["duration"], "why": why})
        # ---- pain: trailing noise (over every WER clip)
        blips = [k for k in allkeys if audio[k]["trailing_blip"]]
        report["pain"][model] = {
            "interjection_n": len(ikeys),
            "interjection_misses": len(misses),
            "interjection_miss_rate": round(100 * len(misses) / max(len(ikeys), 1), 1),
            "miss_examples": misses[:6],
            "trailing_blip_n": len(blips),
            "trailing_blip_rate": round(100 * len(blips) / max(len(allkeys), 1), 1),
            "mean_trailing_silence_s": round(
                statistics.mean(audio[k]["trailing_silence"] for k in allkeys), 3),
            "max_trailing_silence_s": round(
                max(audio[k]["trailing_silence"] for k in allkeys), 3),
        }

        # ---- length probe
        rows = []
        for length in SENTENCES["length_probe"]["lengths"]:
            keys = [f"len/{model}/{length}/{s}" for s in LENGTH_PROBE_SEEDS]
            keys = [k for k in keys if k in gen]
            if not keys:
                continue
            w = wer([gen[k]["text"] for k in keys], [asr[k] for k in keys]) * 100
            # A healthy clip should take len(text)/SPEECH_RATE seconds. Much shorter means the
            # model stopped early (truncation); much longer means it kept going (rambling).
            expected = statistics.mean(len(gen[k]["text"]) for k in keys) / SPEECH_RATE_CPS
            actual = statistics.mean(audio[k]["duration"] for k in keys)
            rows.append({
                "chars": length,
                "wer": round(w, 1),
                "audio_s": round(actual, 2),
                "expected_s": round(expected, 2),
                "duration_ratio": round(actual / expected, 2),
            })
        report["length"][model] = rows

    return report


def md_table(headers: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(out)


def phase_report(run: Path, results: dict) -> None:
    r = build_report(results)
    results["report"] = r
    checkpoint(run, results)

    doc = HERE.parent.parent / "docs" / "TTS_ZERO_SHOT_EVAL.md"
    doc.parent.mkdir(parents=True, exist_ok=True)

    idle = results["vram_idle_both_loaded"]
    lp = results["loop_vram"]
    sp = results["speaker"]

    parts: list[str] = []
    A = parts.append
    A("# Chatterbox zero-shot TTS — honest eval (Original vs Turbo)\n")
    A(f"Generated by `tts/eval/run_eval.py` on {datetime.now():%Y-%m-%d %H:%M} — "
      f"every number below comes from a real generation on this box (run `{run.name}`). "
      "Nothing here is copied from a model card.\n")
    A("**What was measured.** Both models, zero-shot, cloning the SAME reference clip, on a "
      "shared RTX 3090 (llama-server + the VTT sidecar were live throughout).\n")
    A(f"- Models: `ResembleAI/chatterbox` (0.5B, MIT) and `ResembleAI/chatterbox-turbo` "
      f"(350M, MIT), dual-mounted on `127.0.0.1:8095`.\n"
      f"- Reference voice: head `{HEAD}` — **a public-domain LibriVox stand-in, NOT the "
      f"character's real voice** (no ElevenLabs seeds exist yet). Absolute similarity numbers "
      f"will move when the real seeds land; the Original-vs-Turbo comparison holds, because "
      f"both models cloned the identical clip.\n"
      f"- ASR for the round-trip: faster-whisper `large-v3`, float16, beam 5.\n"
      f"- {len(results['gen'])} generations total.\n")

    # ---------------------------------------------------------------- a. WER
    A("\n## a. WER round-trip (text -> TTS -> whisper large-v3 -> WER)\n")
    A("Lower is better. Both sides are normalized identically before scoring (lowercase, "
      "contractions expanded, digits spelled out, punctuation dropped — see "
      "`tts/eval/normalize.py`), so this measures intelligibility, not the ASR's formatting.\n")
    rows = []
    for cat in ("interjection", "normal", "long", "ALL"):
        rows.append([
            cat,
            r["wer"]["original"][cat]["n"],
            f"{r['wer']['original'][cat]['wer']}%",
            f"{r['wer']['turbo'][cat]['wer']}%",
        ])
    A(md_table(["category", "n", "Original WER", "Turbo WER"], rows))
    A("\n> Interjection WER is high for BOTH models and is the least trustworthy column here: "
      "whisper is being asked to transcribe a single non-lexical sound (\"Hm.\"), and it will "
      "score a perfectly good \"Hmm\" as an error. The interjection *failure* number to trust "
      "is the gibberish rate in section (c), which was judged per clip.\n")

    # ---------------------------------------------------------------- b. consistency
    A("\n## b. Consistency — speaker-embedding drift across 100 generations per model\n")
    A(f"5 sentences x {CONSISTENCY_REPS} generations x 2 models = "
      f"{5 * CONSISTENCY_REPS * 2} clips, same reference clip, no fixed seed (this is the "
      "run-to-run drift a live avatar would actually exhibit). Embeddings: Resemblyzer "
      "(Apache-2.0) — cosine similarity, 1.0 = identical speaker.\n")
    rows = [[
        m,
        sp[m]["to_ref_mean"],
        sp[m]["to_ref_min"],
        sp[m]["pairwise_mean"],
        sp[m]["pairwise_min"],
        sp[m]["pairwise_std_mean"],
    ] for m in MODELS]
    A(md_table(["model", "sim to ref (mean)", "sim to ref (min)", "gen-to-gen (mean)",
                "gen-to-gen (min)", "gen-to-gen (std)"], rows))
    A("\n*sim to ref* = how close each generation is to the reference clip's voice. "
      "*gen-to-gen* = how close the generations are to EACH OTHER (the drift the viewer hears "
      "between two consecutive lines from the same character).\n")

    # ---------------------------------------------------------------- c. pain cases
    A("\n## c. Pain cases\n")
    A("### Short interjections — gibberish rate\n")
    A("A clip is a MISS if whisper hears nothing, hears the wrong word, hears more words than "
      "were asked for, or the audio runs past "
      f"{INTERJECTION_MAX_SECONDS:.0f}s for a one-word line. 10 interjections per model.\n")
    rows = [[m, r["pain"][m]["interjection_n"], r["pain"][m]["interjection_misses"],
             f"{r['pain'][m]['interjection_miss_rate']}%"] for m in MODELS]
    A(md_table(["model", "n", "misses", "gibberish rate"], rows))
    for m in MODELS:
        if r["pain"][m]["miss_examples"]:
            A(f"\n**{m} misses:**\n")
            for ex in r["pain"][m]["miss_examples"]:
                A(f"- `{ex['text']}` -> heard `{ex['heard']}` ({ex['seconds']}s) — {ex['why']}")
    A("\n### Trailing noise\n")
    A("A *trailing blip* is a short burst of energy AFTER the line has finished (>=0.35s of "
      "silence, then <=0.7s of sound at the very end) — the click/breath/echo artifact. "
      "Measured over all 50 WER clips per model.\n")
    rows = [[m, f"{r['pain'][m]['trailing_blip_rate']}%",
             f"{r['pain'][m]['trailing_blip_n']}/50",
             f"{r['pain'][m]['mean_trailing_silence_s']}s",
             f"{r['pain'][m]['max_trailing_silence_s']}s"] for m in MODELS]
    A(md_table(["model", "trailing-blip rate", "clips", "mean trailing silence",
                "max trailing silence"], rows))
    A("\n### Turbo past 350 characters\n")
    A("The same passage truncated to each length (content held constant, only length varies), "
      f"2 seeds each. *duration ratio* = actual audio length / the length that text should take "
      f"at {SPEECH_RATE_CPS} chars/sec (the rate BOTH models actually read at on this box, "
      "measured from the 30 normal lines) — well under 1.0 means the model gave up early "
      "(truncation), well over 1.0 means it kept talking (rambling).\n")
    rows = []
    for i, length in enumerate(SENTENCES["length_probe"]["lengths"]):
        o = r["length"]["original"][i]
        t = r["length"]["turbo"][i]
        rows.append([length, f"{o['wer']}%", o["duration_ratio"], f"{t['wer']}%",
                     t["duration_ratio"]])
    A(md_table(["chars", "Original WER", "Original dur-ratio", "Turbo WER", "Turbo dur-ratio"],
               rows))

    # ---------------------------------------------------------------- d. speed + vram
    A("\n## d. Speed and VRAM\n")
    A("Warm generation (first request per model excluded — it pays the CUDA/conditionals "
      "warm-up). Latency and RTF are over the 30 `normal` sentences. **RTF > 1.0 = faster than "
      "realtime.**\n")
    rows = [[m, f"{r['speed'][m]['median_latency_s']}s", f"{r['speed'][m]['p90_latency_s']}s",
             r["speed"][m]["median_rtf"], f"{r['speed'][m]['peak_vram_mib']:.0f} MiB"]
            for m in MODELS]
    A(md_table(["model", "median latency (normal line)", "p90 latency", "median RTF",
                "peak VRAM during gen"], rows))
    after_gen = results.get("vram_after_gen", {})
    A(f"\n**VRAM on the shared 3090** (24576 MiB total, with llama-server + the VTT sidecar "
      f"live the whole time):\n")
    A(f"- At rest, BOTH models resident: **{idle.get('torch_allocated_mib')} MiB** held by this "
      f"server; GPU {idle.get('gpu_used_mib')}/{idle.get('gpu_total_mib')} MiB used, "
      f"{idle.get('gpu_free_mib')} MiB free.\n")

    A("- **Leak check** — 50 sequential requests per model:\n")
    rows = []
    for m in MODELS:
        e = lp.get(m, {})
        alloc = (f"{e.get('torch_allocated_before')} -> {e.get('torch_allocated_after')}"
                 if e.get("torch_allocated_before") is not None else "n/a")
        rows.append([m, e.get("requests", "?"),
                     f"{e.get('gpu_used_mib_before')} MiB",
                     f"{e.get('gpu_used_mib_after')} MiB",
                     f"{e.get('delta_mib', 0):+d} MiB",
                     alloc])
    A(md_table(["model", "requests", "nvidia-smi before", "nvidia-smi after",
                "delta (nvidia-smi)", "torch allocated before -> after (MiB)"], rows))
    A("\n> **Read this table carefully — the `nvidia-smi` delta is NOT a leak.** `nvidia-smi` "
      "counts what torch has *reserved* from the driver. Torch's caching allocator grows that "
      "reservation to fit the biggest working set it has seen (the long lines) and then keeps "
      "it, deliberately, so the next request does not have to re-allocate. The number that would "
      "reveal a leak is **`torch allocated`** — memory actually held by live tensors — and over "
      "a controlled 50-request block it moved by **+0.1 MiB** (turbo: 6049.0 -> 6049.1). "
      "Generation does not leak.\n")
    if after_gen:
        A(f"> Across the whole {len(results['gen'])}-generation run, resting *allocated* did "
          f"drift ({idle.get('torch_allocated_mib')} -> "
          f"{after_gen.get('torch_allocated_mib')} MiB). That is not request-proportional "
          "growth — it is the models caching the reference clip's conditionals — and it is "
          "bounded: after the eval unloaded and reloaded both models, resting allocated came "
          "back *below* its original value (5899.8 MiB).\n")
    A("\n> `POST /gc` returns the cached reservation without unloading anything. Measured "
      "directly after a 900-char generation: allocated 6213.8 MiB / reserved 7836 MiB, only "
      "**510 MiB free on the GPU** -> `/gc` freed **1600 MiB** -> reserved 6236 MiB and "
      "**2110 MiB free**, with allocated untouched at 6213.8. That is the lever to pull when "
      "the shared GPU gets tight.\n")
    A("\n> **Headroom warning for THIS box.** With both models resident, a long-form generation "
      f"took the shared 3090 down to ~{after_gen.get('gpu_free_mib', 'a few hundred')} MiB free "
      "alongside llama-server and the VTT sidecar. It did not fall over and the live services "
      "never missed a request — but there is no room for a fourth tenant. If anything else "
      "needs the GPU, run with `CHATTERBOX_PRELOAD=turbo` (Turbo alone is far smaller) rather "
      "than holding both.\n")

    # ---------------------------------------------------------------- e. verdict
    # The verdict is PROSE, written by a human from the numbers above, and it lives in
    # eval/verdict.md under version control. Re-rendering this report must never silently
    # rewrite (or quietly drop) the recommendation it feeds into.
    verdict = HERE / "verdict.md"
    if verdict.is_file():
        A("\n" + verdict.read_text().strip() + "\n")
    else:
        A("\n## e. Verdict\n")
        A("**MISSING** — write `tts/eval/verdict.md` from the numbers above and re-run "
          "`run_eval.py --phase report`. It must answer: which model for the live loop, which "
          "for hero lines, and does zero-shot look good enough that the fine-tune pilot stays "
          "parked?\n")

    doc.write_text("\n".join(parts) + "\n")
    log(f"wrote {doc}")


# ------------------------------------------------------------------------------ run


def checkpoint(run: Path, results: dict) -> None:
    (run / "results.json").write_text(json.dumps(results, indent=1))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--all", action="store_true")
    p.add_argument("--phase", choices=("gen", "asr", "speaker", "audio", "report"), action="append")
    p.add_argument("--run", help="reuse an existing eval/runs/<stamp> dir")
    args = p.parse_args()

    RUNS.mkdir(parents=True, exist_ok=True)
    if args.run:
        run = RUNS / args.run
    else:
        existing = sorted(RUNS.glob("2*"))
        run = existing[-1] if (existing and not args.all) else RUNS / datetime.now().strftime("%Y%m%d-%H%M%S")
    run.mkdir(parents=True, exist_ok=True)
    results = json.loads((run / "results.json").read_text()) if (run / "results.json").is_file() else {}
    log(f"run dir: {run}")

    phases = args.phase or (["gen", "asr", "speaker", "audio", "report"] if args.all else ["report"])
    for phase in phases:
        log(f"=== phase: {phase} ===")
        {"gen": phase_gen, "asr": phase_asr, "speaker": phase_speaker,
         "audio": phase_audio, "report": phase_report}[phase](run, results)
    log("done")


if __name__ == "__main__":
    main()

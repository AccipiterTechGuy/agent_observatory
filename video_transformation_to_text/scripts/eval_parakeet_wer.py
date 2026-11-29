#!/usr/bin/env python3
"""WER evaluation for the Parakeet engine over a frozen fixture manifest (VTT-3 gate).

Runs vtt.parakeet.transcribe over every fixture in a JSONL manifest
(`{"wav": <path>, "ref": <reference text>, ...}` per line) against ONE model
dir, and writes a JSON report with per-file hypothesis/WER/RTF and the
aggregate WER (total edit errors / total reference words) plus this process's
peak RSS. Run it once per model dir (v2, v3) — one process per engine so the
RSS numbers are honest — and diff the two reports:

    .venv/bin/python scripts/eval_parakeet_wer.py \
        --manifest fixtures_en_manifest.jsonl \
        --model-dir models/parakeet/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8 \
        --out wer_v2.json

Two metrics are reported for every file and in aggregate, BOTH applied
identically to reference and hypothesis for BOTH engines:

- ``raw``  — lowercase, every non-alphanumeric character becomes a space,
  whitespace collapsed. Counts formatting divergence as errors.
- ``norm`` — raw plus inverse-text-normalization neutralization: digit strings
  are expanded to English words (487 -> four hundred eighty seven) and the
  standard spoken abbreviations dr/mr/mrs expand. v3 ships built-in ITN (it
  WRITES "487", "Dr.", "July 17" where v2 spells words out); those are the
  same recognized words in different clothing, not recognition errors, so the
  gate reads the ``norm`` aggregate. Raw stays in the report — nothing hidden.
"""
from __future__ import annotations

import argparse
import json
import re
import resource
import sys
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_NORM_RE = re.compile(r"[^0-9a-zà-öø-ÿа-яёіїєґ]+", re.IGNORECASE | re.UNICODE)

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve "
         "thirteen fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
         "eighty", "ninety")

# The classic spoken-abbreviation set (Whisper's English normalizer does the
# same). Deliberately tiny: anything cleverer starts encoding one engine's style.
_ABBREV = {"dr": "doctor", "mr": "mister", "mrs": "missus"}

# Contraction expansion, applied AFTER punctuation stripping turned "he's" into
# "he s" / "don't" into "don t": the dangling fragment merges into the expanded
# form on BOTH sides, so "he's" (v2 style) and "he is" (v3's ITN style) meet in
# the middle. 's is expanded to "is" — ambiguous with "has"/possessive, but the
# ambiguity costs both engines identically, which is all a regression gate needs.
_FRAGMENTS = {"s": "is", "re": "are", "ve": "have", "ll": "will", "d": "would",
              "m": "am", "t": "not"}
_FRAG_PREV = {"don": "do", "doesn": "does", "didn": "did", "isn": "is",
              "aren": "are", "wasn": "was", "weren": "were", "hasn": "has",
              "haven": "have", "hadn": "had", "won": "will", "wouldn": "would",
              "couldn": "could", "shouldn": "should", "can": "can", "mustn": "must"}


def _int_words(n: int) -> list[str]:
    """0..999999 as English words (no 'and', no hyphens — matches raw tokens)."""
    if n < 20:
        return [_ONES[n]]
    if n < 100:
        tens, ones = divmod(n, 10)
        return [_TENS[tens]] + ([_ONES[ones]] if ones else [])
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        return [_ONES[hundreds], "hundred"] + (_int_words(rest) if rest else [])
    thousands, rest = divmod(n, 1000)
    return _int_words(thousands) + ["thousand"] + (_int_words(rest) if rest else [])


def _expand_token(tok: str) -> list[str]:
    if tok.isdigit() and len(tok) <= 6:
        return _int_words(int(tok))
    return [_ABBREV.get(tok, tok)]


def _expand_contractions(words: list[str]) -> list[str]:
    """Merge apostrophe fragments into full spoken forms (both sides equally)."""
    out: list[str] = []
    i = 0
    while i < len(words):
        word, nxt = words[i], (words[i + 1] if i + 1 < len(words) else None)
        if nxt in _FRAGMENTS:
            if nxt == "t" and word in _FRAG_PREV:
                out.extend([_FRAG_PREV[word], "not"])
                i += 2
                continue
            if nxt != "t":
                out.extend([word, _FRAGMENTS[nxt]])
                i += 2
                continue
        out.append(word)
        i += 1
    return out


def normalize(text: str, *, itn: bool = False) -> list[str]:
    """Lowercase, strip punctuation to spaces, collapse — return the word list.
    With ``itn`` also expand digits/abbreviations/contractions to spoken forms."""
    words = [w for w in _NORM_RE.sub(" ", text.lower()).split() if w]
    if not itn:
        return words
    out: list[str] = []
    for word in _expand_contractions(words):
        out.extend(_expand_token(word))
    return out


def edit_errors(ref: list[str], hyp: list[str]) -> int:
    """Word-level Levenshtein distance (substitutions + deletions + insertions)."""
    if not ref:
        return len(hyp)
    prev = list(range(len(hyp) + 1))
    for i, rw in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, hw in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1,                      # deletion
                         cur[j - 1] + 1,                   # insertion
                         prev[j - 1] + (rw != hw))         # substitution / match
        prev = cur
    return prev[-1]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", required=True, help="JSONL: {'wav': ..., 'ref': ...} per line")
    ap.add_argument("--model-dir", required=True, help="Parakeet model dir to evaluate")
    ap.add_argument("--out", required=True, help="JSON report path")
    ap.add_argument("--cpu-threads", type=int, default=4)
    args = ap.parse_args()

    from vtt import parakeet

    entries = [json.loads(line) for line in
               Path(args.manifest).read_text(encoding="utf-8").splitlines() if line.strip()]
    report: dict = {"model_dir": args.model_dir, "files": [], "manifest": args.manifest}
    totals = {"raw": 0, "norm": 0}
    ref_totals = {"raw": 0, "norm": 0}
    total_audio_s = 0.0
    total_decode_s = 0.0

    for entry in entries:
        wav = Path(entry["wav"])
        opts = types.SimpleNamespace(parakeet_model_dir=args.model_dir,
                                     cpu_threads=args.cpu_threads, language=None)
        t0 = time.time()
        segments, info = parakeet.transcribe(wav, opts)
        elapsed = time.time() - t0
        hyp_text = " ".join(seg.text for seg in segments)
        duration = float(info.duration or 0.0)
        total_audio_s += duration
        total_decode_s += elapsed
        record = {"wav": str(wav), "ref": entry["ref"], "hyp": hyp_text,
                  "audio_s": round(duration, 2), "decode_s": round(elapsed, 2),
                  "rtf": round(elapsed / duration, 4) if duration else None,
                  "language_meta": info.language, "model_label": info.model_label}
        for metric, itn in (("raw", False), ("norm", True)):
            ref_words = normalize(entry["ref"], itn=itn)
            hyp_words = normalize(hyp_text, itn=itn)
            errors = edit_errors(ref_words, hyp_words)
            totals[metric] += errors
            ref_totals[metric] += len(ref_words)
            record[metric] = {"ref_words": len(ref_words), "errors": errors,
                              "wer": round(errors / len(ref_words), 4) if ref_words else None}
        report["files"].append(record)

    report["aggregate"] = {
        metric: {
            "total_ref_words": ref_totals[metric],
            "total_errors": totals[metric],
            "wer": (round(totals[metric] / ref_totals[metric], 4)
                    if ref_totals[metric] else None),
        } for metric in ("raw", "norm")
    }
    report["aggregate"].update({
        "audio_s": round(total_audio_s, 1),
        "decode_s": round(total_decode_s, 1),
        "rtf": round(total_decode_s / total_audio_s, 4) if total_audio_s else None,
        # ru_maxrss is KiB on Linux; includes the loaded encoder — the honest per-engine peak
        "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
    })
    Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    agg = report["aggregate"]
    print(f"{args.model_dir}: WER raw {agg['raw']['wer']:.4f} "
          f"({agg['raw']['total_errors']}/{agg['raw']['total_ref_words']}), "
          f"norm {agg['norm']['wer']:.4f} "
          f"({agg['norm']['total_errors']}/{agg['norm']['total_ref_words']}), "
          f"RTF {agg['rtf']}, peak RSS {agg['peak_rss_mib']} MiB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

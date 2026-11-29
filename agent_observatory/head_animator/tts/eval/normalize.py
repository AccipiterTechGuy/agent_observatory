"""Text normalization for the WER round-trip.

Whisper writes "I'm", "74" and "83%"; our eval sentences say "I am", "seventy four" and
"eighty three percent". Scoring those as errors would measure the ASR's formatting habits,
not the TTS's intelligibility — so BOTH sides go through the same normalizer before jiwer
sees them: lowercase, expand contractions, spell out digits, drop punctuation.

This is the one place the eval could flatter itself, so it is deliberately small and dumb:
it never deletes words, it only rewrites them into one canonical spelling.
"""

from __future__ import annotations

import re

CONTRACTIONS = {
    "i'm": "i am", "it's": "it is", "that's": "that is", "here's": "here is",
    "there's": "there is", "what's": "what is", "let's": "let us", "he's": "he is",
    "she's": "she is", "you're": "you are", "we're": "we are", "they're": "they are",
    "i've": "i have", "you've": "you have", "we've": "we have", "they've": "they have",
    "i'll": "i will", "you'll": "you will", "we'll": "we will", "it'll": "it will",
    "i'd": "i would", "you'd": "you would",
    "don't": "do not", "doesn't": "does not", "didn't": "did not", "isn't": "is not",
    "aren't": "are not", "wasn't": "was not", "weren't": "were not", "haven't": "have not",
    "hasn't": "has not", "hadn't": "had not", "won't": "will not", "wouldn't": "would not",
    "can't": "cannot", "couldn't": "could not", "shouldn't": "should not",
    "cant": "cannot", "can not": "cannot",
}

ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
        "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
        "seventeen", "eighteen", "nineteen"]
TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]


def _int_to_words(n: int) -> str:
    """0..99999 -> words. Matches how the eval sentences spell numbers out."""
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + (f" {ONES[n % 10]}" if n % 10 else "")
    if n < 1000:
        rest = f" and {_int_to_words(n % 100)}" if n % 100 else ""
        return f"{ONES[n // 100]} hundred{rest}"
    if n < 100000:
        thousands = _int_to_words(n // 1000)
        rest = n % 1000
        if not rest:
            return f"{thousands} thousand"
        joiner = " and " if rest < 100 else " "
        return f"{thousands} thousand{joiner}{_int_to_words(rest)}"
    return str(n)


def normalize(text: str) -> str:
    text = text.lower().strip()
    text = text.replace("%", " percent ")
    text = re.sub(r"[’`]", "'", text)
    for short, long in CONTRACTIONS.items():
        text = re.sub(rf"\b{re.escape(short)}\b", long, text)
    text = re.sub(r"(\d),(\d)", r"\1\2", text)  # 8,031 -> 8031
    text = re.sub(r"\d+", lambda m: _int_to_words(int(m.group())), text)
    text = re.sub(r"[^a-z' ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text

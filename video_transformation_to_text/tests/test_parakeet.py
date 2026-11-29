"""Pure tests for vtt.parakeet — word grouping, segment splitting, overlap dedup.

NO network, NO sherpa-onnx model load, NO model download: every test
feeds handcrafted token/timestamp lists or tiny Word objects directly, never
calls the real recognizer. The only `transcribe` test points at a nonexistent
model dir so the missing-dir guard fires before any sherpa-onnx use.
"""
import types

import pytest

from vtt import parakeet
from vtt.parakeet import _MAX_GAP_S, _MAX_SPAN_S


# Word factory: the production Word duck-types fine, but SimpleNamespace also works
# for _group_segments / _dedup_overlap which only read .start/.end/.word.
def W(start, end, word):
    return parakeet.Word(start, end, word)


# --------------------------- _build_words --------------------------------- #

def test_build_words_ascii_space_sentinel():
    # leading ASCII space marks a word start (sherpa-onnx 1.13.2 for this model)
    tokens = [" Hello", " there"]
    timestamps = [0.0, 0.5]
    durations = [0.5, 0.5]
    words = parakeet._build_words(tokens, timestamps, durations, duration=2.0)
    assert [w.word for w in words] == ["Hello", "there"]
    assert words[0].start == 0.0
    assert words[1].start == 0.5             # word.start comes from timestamps[i]


def test_build_words_u2581_sentinel():
    # other NeMo builds use SentencePiece U+2581 ('▁') as the word-start mark
    tokens = ["▁Hello", "▁world"]
    timestamps = [1.0, 1.4]
    durations = [0.4, 0.4]
    words = parakeet._build_words(tokens, timestamps, durations, duration=3.0)
    assert [w.word for w in words] == ["Hello", "world"]
    assert words[0].start == 1.0


def test_build_words_punctuation_attaches_to_previous_word():
    # punctuation tokens carry no word-start prefix -> they attach to the current word
    tokens = [" Hi", ",", " there", "."]
    timestamps = [0.0, 0.3, 0.5, 0.9]
    durations = [0.3, 0.0, 0.4, 0.0]
    words = parakeet._build_words(tokens, timestamps, durations, duration=2.0)
    assert [w.word for w in words] == ["Hi,", "there."]


def test_build_words_final_end_clamped_to_duration():
    # last word's end = last_ts + last_dur, but clamped to the clip duration
    tokens = [" word"]
    timestamps = [9.0]
    durations = [5.0]                         # 9.0 + 5.0 = 14.0 would overrun
    words = parakeet._build_words(tokens, timestamps, durations, duration=10.0)
    assert len(words) == 1
    assert words[0].end == 10.0              # clamped to duration


def test_build_words_empty_tokens():
    assert parakeet._build_words([], [], [], duration=5.0) == []


# --------------------------- _group_segments ------------------------------ #

def test_group_segments_single_when_nothing_triggers():
    words = [W(0.0, 0.4, "alpha"), W(0.4, 0.8, "beta"), W(0.8, 1.2, "gamma")]
    segs = parakeet._group_segments(words, duration=2.0)
    assert len(segs) == 1
    assert segs[0].text == "alpha beta gamma"
    assert segs[0].start == 0.0
    assert segs[0].end == 1.2


def test_group_segments_splits_on_sentence_end():
    words = [W(0.0, 0.4, "Hello."), W(0.4, 0.8, "World")]
    segs = parakeet._group_segments(words, duration=2.0)
    assert [s.text for s in segs] == ["Hello.", "World"]


@pytest.mark.parametrize("ender", ["End.", "End?", "End!"])
def test_group_segments_splits_on_each_sentence_ender(ender):
    words = [W(0.0, 0.4, ender), W(0.4, 0.8, "Next")]
    segs = parakeet._group_segments(words, duration=2.0)
    assert len(segs) == 2


def test_group_segments_splits_on_large_gap():
    # gap from first word's end (0.4) to second word's start exceeds _MAX_GAP_S
    g = _MAX_GAP_S + 0.5
    words = [W(0.0, 0.4, "one"), W(0.4 + g, 0.4 + g + 0.4, "two")]
    segs = parakeet._group_segments(words, duration=10.0)
    assert [s.text for s in segs] == ["one", "two"]


def test_group_segments_splits_on_long_span():
    # cumulative span from segment start exceeds _MAX_SPAN_S -> force a new segment
    span = _MAX_SPAN_S + 2.0
    # words packed close in time (no gap split), but the running span gets long
    words = [W(0.0, 0.4, "a"), W(0.4, 0.8, "b"), W(span, span + 0.4, "c")]
    # 'c' would also trip the gap rule; use a tightly-packed long run instead:
    words = [W(i * 0.5, i * 0.5 + 0.5, f"w{i}") for i in range(int(span / 0.5) + 1)]
    segs = parakeet._group_segments(words, duration=span + 5.0)
    assert len(segs) >= 2                     # the long span forced at least one split


# ----------------------------- _dedup_overlap ----------------------------- #

def test_dedup_overlap_keeps_longer_of_two_overlapping():
    # a cut copy ("Stand") overlaps the complete copy ("Standard") in time
    words = [W(10.0, 10.5, "Stand"), W(10.2, 10.9, "Standard")]
    out = parakeet._dedup_overlap(words)
    assert len(out) == 1                      # one dropped
    assert out[0].word == "Standard"          # the longer text survives


def test_dedup_overlap_keeps_all_when_no_time_overlap():
    # "really really really" — disjoint times -> NONE deduped even though text equal
    words = [W(0.0, 0.4, "really"), W(0.5, 0.9, "really"), W(1.0, 1.4, "really")]
    out = parakeet._dedup_overlap(words)
    assert len(out) == 3
    assert [w.word for w in out] == ["really", "really", "really"]


def test_dedup_overlap_empty():
    assert parakeet._dedup_overlap([]) == []


def test_dedup_overlap_sorts_by_start():
    # given out-of-order input, output is sorted by .start
    words = [W(2.0, 2.4, "c"), W(0.0, 0.4, "a"), W(1.0, 1.4, "b")]
    out = parakeet._dedup_overlap(words)
    assert [w.word for w in out] == ["a", "b", "c"]


# --------------------------- _group_vad_segments -------------------------- #
# Pure helper: VAD picks silence cut-points; this packs consecutive speech runs
# into windows whose span (last_end - group_start) stays <= max_span_samples.
# Bounds are (start_sample, end_sample); small integers + an explicit cap below.

def test_group_vad_segments_several_short_fit_one_window():
    # three short speech runs that together span 0..90 <= 100 -> a single window
    bounds = [(0, 30), (40, 60), (70, 90)]
    out = parakeet._group_vad_segments(bounds, max_span_samples=100)
    assert out == [(0, 90)]                    # spans first.start .. last.end


def test_group_vad_segments_splits_when_span_exceeds_cap():
    # adding (120,150) to a group starting at 0 would span 150 > 100 -> new window
    bounds = [(0, 30), (40, 60), (120, 150), (160, 180)]
    out = parakeet._group_vad_segments(bounds, max_span_samples=100)
    assert out == [(0, 60), (120, 180)]


def test_group_vad_segments_single_overlong_bound_own_window():
    # a lone bound longer than the cap (0..250 > 100) becomes its own window
    bounds = [(0, 250)]
    out = parakeet._group_vad_segments(bounds, max_span_samples=100)
    assert out == [(0, 250)]


def test_group_vad_segments_overlong_bound_among_others():
    # short run fits, then an over-long run forces its own window, then another
    bounds = [(0, 40), (50, 400), (410, 430)]
    out = parakeet._group_vad_segments(bounds, max_span_samples=100)
    # (0,40): start group; (50,400) span=400>100 -> close (0,40), start (50,400);
    # (410,430) span=410-50=360>100 -> close (50,400), start (410,430)
    assert out == [(0, 40), (50, 400), (410, 430)]


def test_group_vad_segments_empty():
    assert parakeet._group_vad_segments([], max_span_samples=100) == []


# ----------------------------- _resolve_vad ------------------------------- #

def test_resolve_vad_prefers_env(tmp_path, monkeypatch):
    vad = tmp_path / "custom_vad.onnx"
    vad.write_bytes(b"x")
    monkeypatch.setenv("VTT_VAD_MODEL", str(vad))
    assert parakeet._resolve_vad(tmp_path / "model") == vad


def test_resolve_vad_model_dir_sibling(tmp_path, monkeypatch):
    monkeypatch.delenv("VTT_VAD_MODEL", raising=False)
    sibling = tmp_path / "silero_vad.onnx"
    sibling.write_bytes(b"x")
    model_dir = tmp_path / "some-parakeet-model"
    assert parakeet._resolve_vad(model_dir) == sibling


def test_resolve_vad_none_when_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("VTT_VAD_MODEL", raising=False)
    # model_dir.parent has no silero_vad.onnx; bundled default may or may not exist,
    # but pointing at an isolated tmp tree whose parent is empty should yield None
    # unless the real bundled model is present — assert it's None or the real path.
    res = parakeet._resolve_vad(tmp_path / "sub" / "model")
    assert res is None or res.name == "silero_vad.onnx"


# ----------------------------- Seg / Word / Info -------------------------- #

def test_word_exposes_writer_attrs():
    w = parakeet.Word(1.0, 2.0, "hi", probability=0.7)
    assert (w.start, w.end, w.word, w.probability) == (1.0, 2.0, "hi", 0.7)
    # default probability when omitted
    assert parakeet.Word(0.0, 1.0, "x").probability == 1.0


def test_seg_exposes_writer_attrs():
    words = [parakeet.Word(0.0, 1.0, "hi")]
    s = parakeet.Seg(0.0, 1.0, "hi there", words=words)
    assert s.start == 0.0
    assert s.end == 1.0
    assert s.text == "hi there"
    assert s.words == words
    # greedy decoding exposes no segment-level probabilities
    assert s.avg_logprob is None
    assert s.no_speech_prob is None


def test_info_exposes_writer_attrs():
    info = parakeet.Info("auto", duration=12.5)
    assert info.language == "auto"
    assert info.language_probability is None      # never a fabricated confidence
    assert info.duration == 12.5
    assert info.model_label == "parakeet-tdt-0.6b-v3"


# ------------------- v3 special-token filter (VTT-3) ----------------------- #

def test_build_words_drops_special_control_tokens():
    # v3's tokens.txt has 262 dormant <|...|> control tokens; none may leak
    tokens = [" Hallo", "<|de|>", " Welt", " <|emo:undefined|>", "!"]
    timestamps = [0.0, 0.2, 0.5, 0.8, 0.9]
    durations = [0.2, 0.0, 0.3, 0.0, 0.0]
    words = parakeet._build_words(tokens, timestamps, durations, duration=2.0)
    assert [w.word for w in words] == ["Hallo", "Welt!"]


def test_build_words_all_special_tokens_yield_no_words():
    words = parakeet._build_words(["<|en|>", " <|pnc|>"], [0.0, 0.1], [0.1, 0.1], 1.0)
    assert words == []


def test_scrub_specials_cleans_raw_text_surface():
    assert parakeet._scrub_specials("Hallo <|de|> Welt") == "Hallo Welt"
    assert parakeet._scrub_specials("<|en|><|pnc|>ok") == "ok"
    clean = "nothing special here"
    assert parakeet._scrub_specials(clean) is clean          # fast path untouched


# ---------------------- sherpa version floor (VTT-3) ----------------------- #

@pytest.mark.parametrize("version", ["1.12.13", "1.10.46", "1.0.0"])
def test_sherpa_below_floor_is_a_loud_unavailable(version):
    # below 1.12.26 the v3 model SILENTLY DROPS WORDS (k2-fsa #2605) — the one
    # failure mode an honest engine must never ship
    with pytest.raises(parakeet.ParakeetUnavailable, match="SILENTLY DROP WORDS"):
        parakeet._check_sherpa_floor(version)


@pytest.mark.parametrize("version", ["1.12.26", "1.13.4", "1.99.0", None, "", "dev", "1.13.4rc1"])
def test_sherpa_at_or_above_floor_or_unparseable_passes(version):
    parakeet._check_sherpa_floor(version)                    # must not raise


# ------------------------ honest model label (VTT-3) ----------------------- #

def test_model_label_derives_from_the_dir_that_actually_ran():
    from pathlib import Path
    assert parakeet._model_label(Path("sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8")) \
        == "parakeet-tdt-0.6b-v3"
    # the documented VTT_PARAKEET_DIR rollback to v2 must not ship a v3 header
    assert parakeet._model_label(Path("sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8")) \
        == "parakeet-tdt-0.6b-v2"
    assert parakeet._model_label(Path("my-custom-model")) == "parakeet (my-custom-model)"


# --------------------- language contract guard (VTT-3) --------------------- #

def test_transcribe_refuses_out_of_set_language_before_model_resolution(tmp_path):
    # UnsupportedLanguageError must win over ParakeetUnavailable: the language
    # gate fires BEFORE the (missing) model dir is even looked at
    from vtt.asr import UnsupportedLanguageError
    missing = tmp_path / "no_such_model_dir"
    opts = types.SimpleNamespace(parakeet_model_dir=str(missing), cpu_threads=4,
                                 language="ja")
    with pytest.raises(UnsupportedLanguageError):
        parakeet.transcribe("nonexistent.wav", opts)


# ----------------------------- ParakeetUnavailable ------------------------ #

def test_transcribe_raises_unavailable_for_missing_model_dir(tmp_path):
    # the missing-dir guard must fire BEFORE any sherpa-onnx import/use
    missing = tmp_path / "no_such_model_dir"
    assert not missing.exists()
    opts = types.SimpleNamespace(parakeet_model_dir=str(missing), cpu_threads=4)
    with pytest.raises(parakeet.ParakeetUnavailable):
        parakeet.transcribe("nonexistent.wav", opts)


def test_warm_raises_unavailable_for_missing_model_dir(tmp_path):
    # warm() must surface the SAME real reason as transcribe() — no silent success.
    missing = tmp_path / "no_such_model_dir"
    opts = types.SimpleNamespace(parakeet_model_dir=str(missing), cpu_threads=4)
    with pytest.raises(parakeet.ParakeetUnavailable):
        parakeet.warm(opts)


def test_warm_populates_the_recognizer_cache(monkeypatch):
    calls = []
    monkeypatch.setattr(parakeet, "_recognizer", lambda model_dir, cpu_threads: calls.append((model_dir, cpu_threads)))
    opts = types.SimpleNamespace(parakeet_model_dir=None, cpu_threads=8)
    parakeet.warm(opts)
    assert calls == [(parakeet._DEFAULT_MODEL_DIR, 8)]

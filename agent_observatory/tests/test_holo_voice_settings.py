"""HologramChat speech settings: ONE server-owned preference (card 2026-10-30, A + A0.2).

The engine that speaks, the engine that transcribes and the hands-free pause live in the
operator settings store (``holo`` block). Station, floaters, the HGC Gallery and web Settings
all read/write it. Legacy storage (the desktop app's config.json, one browser's localStorage)
is migration input only: imported once, deterministically, with conflicts recorded.
"""
from __future__ import annotations

import ast
import json
import os

import pytest
import yaml
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "ops.yaml"))
    monkeypatch.setenv("OBSERVATORY_HOLO_NATIVE_CONFIG", str(tmp_path / "native.json"))
    from operator_settings import store as s
    return s


def _native(tmp_path, **audio):
    (tmp_path / "native.json").write_text(json.dumps({"audio": audio}), encoding="utf-8")


def test_defaults_are_kokoro_service_default_stt_and_three_seconds(store):
    v = store.effective_holo_voice()
    assert (v["tts_engine"], v["stt_engine"], v["silence_ms"]) == ("kokoro", "", 3000)
    assert v["provenance"] == {"tts_engine": "default", "stt_engine": "default",
                               "silence_ms": "default"}
    assert v["conflicts"] == []


def test_writes_are_strict_and_a_refused_write_changes_nothing(store):
    store.save({"holo": {"tts_engine": "chatterbox"}})
    for bad in ({"tts_engine": "espeak"}, {"stt_engine": "whisper"}, {"silence_ms": 2500},
                {"silence_ms": True}, {"silence_ms": "3000"}, {"talk_mode": "web"},
                {"voice": "af_heart"}, {"updated_by": "browser"}):
        with pytest.raises(ValueError):
            store.save({"holo": bad})
    assert store.effective_holo_voice()["tts_engine"] == "chatterbox"


def test_revision_bumps_only_on_a_real_change_and_records_who(store):
    r0 = store.effective_holo_voice()["revision"]
    store.save({"holo": {"tts_engine": "chatterbox", "updated_by": "station"}})
    v = store.effective_holo_voice()
    assert v["revision"] == r0 + 1 and v["updated_by"] == "station"
    store.save({"holo": {"tts_engine": "chatterbox"}})          # same value: no bump
    assert store.effective_holo_voice()["revision"] == r0 + 1


def test_unrelated_settings_survive_a_speech_write(store):
    store.save({"suite": {"start_voice": False}, "chat_history": {"transcript_source": "provider"}})
    store.save({"holo": {"silence_ms": 1500}})
    d = store.load()
    assert d["suite"]["start_voice"] is False
    assert d["chat_history"]["transcript_source"] == "provider"


def test_a_stored_talk_mode_never_loads_and_is_dropped_by_the_next_save(store, tmp_path):
    (tmp_path / "ops.yaml").write_text("holo:\n  talk_mode: web\n", encoding="utf-8")
    v = store.effective_holo_voice()
    assert v["retired_talk_mode"] == "web"          # reported, never acted on
    assert "talk_mode" not in store.load()["holo"]
    store.save({"holo": {"silence_ms": 2000}})
    raw = yaml.safe_load((tmp_path / "ops.yaml").read_text(encoding="utf-8"))
    assert "talk_mode" not in raw["holo"]
    # remembered as a migration fact only
    assert raw["holo"]["migration"]["retired_talk_mode"] == "web"
    assert store.effective_holo_voice()["retired_talk_mode"] == "web"


def test_native_migration_imports_real_choices_once(store, tmp_path):
    _native(tmp_path, tts_engine="chatterbox", stt_engine="nemotron", silence_ms=1200)
    v = store.effective_holo_voice()
    assert (v["tts_engine"], v["stt_engine"], v["silence_ms"]) == ("chatterbox", "nemotron", 1200)
    assert set(v["provenance"].values()) == {"native"}
    rec = store.load()["holo"]["migration"]["native"]
    # idempotent: a later change in the native file is NOT re-imported
    _native(tmp_path, tts_engine="kokoro", stt_engine="parakeet", silence_ms=600)
    v2 = store.effective_holo_voice()
    assert (v2["tts_engine"], v2["stt_engine"], v2["silence_ms"]) == ("chatterbox", "nemotron", 1200)
    assert store.load()["holo"]["migration"]["native"] == rec


def test_native_empty_engines_and_the_shipped_pause_are_not_choices(store, tmp_path):
    _native(tmp_path, tts_engine="", stt_engine="", silence_ms=3000)
    v = store.effective_holo_voice()
    assert set(v["provenance"].values()) == {"default"}
    assert store.load()["holo"]["migration"]["native"]["imported"] == {}


def test_native_invalid_or_corrupt_values_are_recorded_not_imported(store, tmp_path):
    _native(tmp_path, tts_engine="piper", silence_ms=2500)
    store.effective_holo_voice()
    rec = store.load()["holo"]["migration"]["native"]
    assert set(rec["rejected"]) == {"tts_engine", "silence_ms"}
    assert store.effective_holo_voice()["tts_engine"] == "kokoro"


def test_corrupt_native_file_is_reported_and_not_fatal(store, tmp_path):
    (tmp_path / "native.json").write_text("{nope", encoding="utf-8")
    assert store.effective_holo_voice()["tts_engine"] == "kokoro"
    assert "unreadable" in store.load()["holo"]["migration"]["native"]["error"]


def test_browser_import_is_deterministic_native_first_then_browser(store, tmp_path):
    _native(tmp_path, tts_engine="chatterbox")
    # the browser import arrives FIRST in time, but native still outranks it
    rec = store.import_browser_holo_voice({"tts_engine": "kokoro", "stt_engine": "nemotron",
                                           "silence_ms": "800"})
    v = store.effective_holo_voice()
    assert v["tts_engine"] == "chatterbox" and v["provenance"]["tts_engine"] == "native"
    assert v["stt_engine"] == "nemotron" and v["provenance"]["stt_engine"] == "browser"
    assert v["silence_ms"] == 800
    assert rec["conflicts"]["tts_engine"] == {"legacy": "kokoro", "kept": "chatterbox",
                                              "kept_from": "native"}
    assert [c["field"] for c in v["conflicts"]] == ["tts_engine"]


def test_stale_browser_storage_never_overwrites_a_later_operator_choice(store):
    store.save({"holo": {"tts_engine": "chatterbox", "silence_ms": 1500}})
    rec = store.import_browser_holo_voice({"tts_engine": "kokoro", "silence_ms": 400})
    v = store.effective_holo_voice()
    assert (v["tts_engine"], v["silence_ms"]) == ("chatterbox", 1500)
    assert set(rec["conflicts"]) == {"tts_engine", "silence_ms"} and rec["imported"] == {}
    # a conflict stops being reported once the operator moves on from the kept value
    store.save({"holo": {"tts_engine": "kokoro"}})
    assert [c["field"] for c in store.effective_holo_voice()["conflicts"]] == ["silence_ms"]


def test_repeated_identical_browser_import_changes_nothing(store):
    store.import_browser_holo_voice({"stt_engine": "parakeet"})
    r = store.effective_holo_voice()["revision"]
    rec = store.import_browser_holo_voice({"stt_engine": "parakeet"})
    assert rec["imported"] == {} and rec["matched"] == ["stt_engine"]
    assert store.effective_holo_voice()["revision"] == r


def test_an_operator_write_runs_the_native_import_first(store, tmp_path):
    """Otherwise a native value could land AFTER an operator choice and look like it won."""
    _native(tmp_path, tts_engine="chatterbox", stt_engine="nemotron")
    store.save({"holo": {"tts_engine": "kokoro"}})
    v = store.effective_holo_voice()
    assert v["tts_engine"] == "kokoro" and v["provenance"]["tts_engine"] == "operator"
    assert v["stt_engine"] == "nemotron"             # the untouched field was still imported


def test_choices_match_the_station_and_the_speech_service():
    """Both Settings surfaces must offer the SAME values: the Station's pause list, its STT
    engines and the speech service's engine allowlist."""
    from operator_settings import store
    tree = ast.parse(open(os.path.join(ROOT, "heads", "station.py"), encoding="utf-8").read())
    consts = {t.id: ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
              for t in n.targets if isinstance(t, ast.Name)
              and t.id in ("VAD_CHOICES", "STT_ENGINES", "TTS_ENGINES")}
    assert tuple(int(v) for v, _ in consts["VAD_CHOICES"]) == store.HOLO_SILENCE_MS_CHOICES
    assert tuple(consts["STT_ENGINES"]) == tuple(e for e in store.HOLO_STT_ENGINES if e)
    assert tuple(consts["TTS_ENGINES"]) == store.HOLO_TTS_ENGINES
    vtt = open(os.path.join(ROOT, "voice", "vtt_client.py"), encoding="utf-8").read()
    for e in store.HOLO_STT_ENGINES:
        if e:
            assert f'"{e}"' in vtt


@pytest.fixture
def client(store):
    import app
    return TestClient(app.app)


def test_settings_api_reads_writes_and_imports(client):
    d = client.get("/api/settings").json()
    assert d["holo_voice"]["tts_engine"] == "kokoro"
    r = client.post("/api/settings", json={"holo": {"tts_engine": "chatterbox"}})
    assert r.status_code == 200 and r.json()["holo_voice"]["tts_engine"] == "chatterbox"
    r = client.post("/api/settings", json={"holo_legacy_import": {
        "source": "browser", "values": {"tts_engine": "kokoro", "stt_engine": "nemotron"}}})
    body = r.json()
    assert r.status_code == 200 and body["holo_legacy_import"]["imported"] == {
        "stt_engine": {"value": "nemotron", "replaced_default": ""}}
    assert body["holo_voice"]["tts_engine"] == "chatterbox"
    assert client.post("/api/settings", json={"holo_legacy_import": {
        "source": "native", "values": {}}}).status_code == 400
    assert client.post("/api/settings", json={"holo": {"talk_mode": "web"}}).status_code == 400
    # the heads see the SAME value in their feed
    assert client.get("/api/heads/assignments").json()["voice_settings"]["tts_engine"] == "chatterbox"


def _settings_html():
    return open(os.path.join(ROOT, "templates", "settings.html"), encoding="utf-8").read()


def test_settings_page_has_working_desktop_speech_controls_not_rollback_ones():
    s = _settings_html()
    assert not __import__("re").search(r"\brollback\b", s, __import__("re").I)
    assert "mode=web" not in s and "HOLO_TALK_MODE" not in s
    assert "localStorage" not in s.split('data-section="holochat_voice"')[1].split(
        'data-section="chat_history"')[0]
    for needle in ('id="tts-engine"', 'id="voice-engine"', 'id="vad-silence"',
                   'id="holo-engines"', 'href="/credits/voice"'):
        assert needle in s
    vad = s[s.index('id="vad-silence"'):]
    vad = vad[:vad.index("</select>")]
    from operator_settings import store
    assert [int(v) for v in __import__("re").findall(r'value="(\d+)"', vad)] == \
        list(store.HOLO_SILENCE_MS_CHOICES)
    assert "same saved values" in s and "Station" in s


def test_settings_js_writes_the_server_and_imports_legacy_keys_once():
    js = open(os.path.join(ROOT, "static", "settings.js"), encoding="utf-8").read()
    block = js[js.index("HologramChat — speech settings"):js.index("Crew Train defaults")]
    assert "localStorage.setItem" not in block
    assert '{ holo: body }' in block and "holo_legacy_import" in block
    for key in ("holo_tts_engine", "obs.talk.voiceEngine", "obs.talk.vadSilenceMs"):
        assert key in block
    # keys are removed only after a SUCCESSFUL import
    imp = block[block.index("function importLegacyHoloVoice"):block.index("function pollHoloVoice")]
    assert imp.index("if (!res.ok) return;") < imp.index("localStorage.removeItem(HOLO_LEGACY_KEYS[k])")
    assert '"/api/voice/engines"' in block


def test_gallery_dials_the_configured_sidecar_port(client, monkeypatch):
    """window.SUITE_SIDECAR_PORT was read but never set: a relocated sidecar left the
    Gallery's voice catalog dialling :8178 (found in the 2026-10-30 isolated trial)."""
    monkeypatch.setenv("STT_PORT", "18278")
    assert "window.SUITE_SIDECAR_PORT = 18278;" in client.get("/gcg-gallery").text
    monkeypatch.setenv("STT_PORT", "not-a-port")
    assert "window.SUITE_SIDECAR_PORT = 8178;" in client.get("/gcg-gallery").text


def test_panes_do_not_inherit_the_chatterbox_endpoint():
    from observatory import config
    assert config.is_pane_scrubbed_env_key("CHATTERBOX_PORT")
    assert config.is_pane_scrubbed_env_key("CHATTERBOX_URL")
    assert not config.is_pane_scrubbed_env_key("HF_HOME")



def test_canonical_values_without_provenance_still_beat_legacy(store, tmp_path):
    """AU P2: a canonical YAML block with no provenance normalised to 'default' and the native
    import overwrote it with zero conflicts recorded."""
    (tmp_path / "ops.yaml").write_text(
        "holo:\n  tts_engine: kokoro\n  stt_engine: parakeet\n  silence_ms: 6000\n",
        encoding="utf-8")
    _native(tmp_path, tts_engine="chatterbox", stt_engine="nemotron", silence_ms=1200)
    v = store.effective_holo_voice()
    assert (v["tts_engine"], v["stt_engine"], v["silence_ms"]) == ("kokoro", "parakeet", 6000)
    assert set(v["provenance"].values()) == {"operator"}
    assert {c["field"] for c in v["conflicts"]} == {"tts_engine", "stt_engine", "silence_ms"}
    assert all(c["source"] == "native" for c in v["conflicts"])


def test_an_invalid_hand_edited_value_is_not_canonical(store, tmp_path):
    (tmp_path / "ops.yaml").write_text("holo:\n  tts_engine: piper\n", encoding="utf-8")
    _native(tmp_path, tts_engine="chatterbox")
    v = store.effective_holo_voice()
    assert v["tts_engine"] == "chatterbox" and v["provenance"]["tts_engine"] == "native"


def test_settings_js_shows_cancelling_recovery_and_real_stt_status():
    """AU rework #2 P2: both Settings surfaces kept only queued/running as progress."""
    with open(os.path.join(ROOT, "static", "settings.js"), encoding="utf-8") as fh:
        js = fh.read()
    for needle in ('cancelling: ["Cancelling…"', 'recovering: ["Recovering…"',
                   'job.phase === "recovery"', 'job.state === "cancelling"',
                   "STT_WORDS[e.status]", 'failed: "cannot run here"', 'checking: "checking…"'):
        assert needle in js, needle


def test_settings_shows_a_started_engine_and_offers_stop():
    with open(os.path.join(ROOT, "static", "settings.js"), encoding="utf-8") as fh:
        js = fh.read()
    for needle in ('ready: ["Running · ready"', 'stopping: ["Stopping…"', 'stop: "Stop"',
                   'st.selected && st.state === "stopped"', 'indexOf(job.error) < 0'):
        assert needle in js, needle
    with open(os.path.join(ROOT, "heads", "station.py"), encoding="utf-8") as fh:
        station = fh.read()
    for needle in ('"stop": "Stop"', '"stopping": "stopping…"', '"ready": "running, ready"'):
        assert needle in station, needle


def test_the_engine_route_tells_the_door_which_engine_is_selected(client, monkeypatch):
    from api import voice_service
    seen = {}

    def request(engine, action, config, *, start_after=False, selected=""):
        seen.update(engine=engine, action=action, start_after=start_after, selected=selected)
        return {"id": "j"}, True
    monkeypatch.setattr(voice_service.voice_ops, "request", request)
    client.post("/api/settings", json={"holo": {"tts_engine": "chatterbox"}})
    assert client.post("/api/voice/engines/chatterbox/install", json={}).status_code == 202
    assert seen == {"engine": "chatterbox", "action": "install", "start_after": False,
                    "selected": "chatterbox"}


def test_the_engine_route_refuses_stopping_kokoro(client):
    r = client.post("/api/voice/engines/kokoro/stop", json={})
    assert r.status_code == 400 and "speech-to-text" in r.json()["error"]


def test_an_explicit_native_choice_equal_to_the_default_still_outranks_the_browser(store,
                                                                                   tmp_path):
    """AU rework #4 (A2): native kokoro == the shipped default was recorded 'matched' with
    provenance default, so a stale browser chatterbox replaced it with no conflict."""
    _native(tmp_path, tts_engine="kokoro", silence_ms=3000)       # 3000 = shipped, not a choice
    v = store.effective_holo_voice()
    assert v["tts_engine"] == "kokoro" and v["provenance"]["tts_engine"] == "native"
    assert v["provenance"]["silence_ms"] == "default"
    assert store.load()["holo"]["migration"]["native"]["matched"] == ["tts_engine"]
    rev = v["revision"]
    rec = store.import_browser_holo_voice({"tts_engine": "chatterbox", "silence_ms": 1200})
    v = store.effective_holo_voice()
    assert v["tts_engine"] == "kokoro" and v["provenance"]["tts_engine"] == "native"
    assert rec["conflicts"]["tts_engine"] == {"legacy": "chatterbox", "kept": "kokoro",
                                              "kept_from": "native"}
    assert [c["field"] for c in v["conflicts"]] == ["tts_engine"]
    # the pause was never chosen natively, so the browser's choice is imported
    assert v["silence_ms"] == 1200 and v["provenance"]["silence_ms"] == "browser"
    assert v["revision"] == rev + 1


def test_the_other_direction_and_a_default_matching_browser_choice(store, tmp_path):
    # native chatterbox (not the default) vs browser kokoro (the default): native wins, conflict
    _native(tmp_path, tts_engine="chatterbox")
    rec = store.import_browser_holo_voice({"tts_engine": "kokoro"})
    assert store.effective_holo_voice()["tts_engine"] == "chatterbox"
    assert rec["conflicts"]["tts_engine"]["kept_from"] == "native"


def test_a_browser_choice_equal_to_the_default_outranks_a_later_browser(store, tmp_path):
    # no native file: the first browser's explicit kokoro is a choice; a second browser's
    # stale chatterbox is a conflict, not an import
    store.import_browser_holo_voice({"tts_engine": "kokoro"})
    v = store.effective_holo_voice()
    assert v["tts_engine"] == "kokoro" and v["provenance"]["tts_engine"] == "browser"
    rec = store.import_browser_holo_voice({"tts_engine": "chatterbox"})
    assert store.effective_holo_voice()["tts_engine"] == "kokoro"
    assert rec["conflicts"]["tts_engine"]["kept_from"] == "browser"


def test_an_empty_engine_is_never_a_choice_from_any_source(store, tmp_path):
    _native(tmp_path, stt_engine="")
    store.import_browser_holo_voice({"stt_engine": ""})            # an API client posting ""
    v = store.effective_holo_voice()
    assert v["stt_engine"] == "" and v["provenance"]["stt_engine"] == "default"
    store.import_browser_holo_voice({"stt_engine": "parakeet"})
    v = store.effective_holo_voice()
    assert v["stt_engine"] == "parakeet" and v["provenance"]["stt_engine"] == "browser"

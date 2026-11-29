"""PER-HEAD, PER-ENGINE VOICE ASSIGNMENT (head gallery) + its seam with Settings.

The contract under test (per-engine ruling, 2026-07-18 — RESTRICTS the custom-only seam further):
  1. Settings owns exactly ONE thing: the ENGINE — always kokoro or chatterbox, never "Auto"/"" (a
     stored ""/"auto"/unknown value, including a stale pre-TTS-2 "piper", migrates to kokoro). There
     is no global VOICE pick any more; `holo_tts_voice` is a stale key, ignored and cleared.
  2. A head's voice assignment lives in head.json's per-engine MAP: {"kokoro": id, "chatterbox": id}
     — an absent/empty entry means that engine's own default. Two OLDER shapes still load: the flat
     {"engine","id"} pair upgrades into the map under its own named engine; a bare legacy flat
     string has no engine to file it under and degrades to {} (unusable the moment its engine went
     unnamed). Both upgrade to the map shape on next save.
  3. The gallery picker follows the Settings engine: chatterbox lists the DISK custom clones
     (heads/*/voice/ref.wav — unchanged); kokoro lists the FULL installed catalog, read live from
     the sidecar's /tts_catalog (the same source Settings used) — kokoro has no disk-clone
     mechanism of its own.
  4. Precedence collapses to two tiers: the head's pick FOR THE ACTIVE ENGINE, else that engine's
     own default. The engine is always one of the two explicit picks.
  5. resolveVoicePick (voice.js) is the ONE shared browser implementation (the gallery calls it; the
     browser /talk lanes that also did retired on 2026-10-30). The engine itself is server-owned
     since then: voice.js globalVoicePick reads GET /api/heads/voice_settings, never localStorage.

House style (see test_tts_voice_settings.py): pure/server modules get REAL behavioral tests; the
routes are driven in-process over ASGI; and the browser precedence is EXECUTED, not string-matched:
voice.js is loaded in node with a stub window and the matrix is asserted against the real function.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import textwrap
import urllib.error
from pathlib import Path

import pytest

import app
from head_animator import heads

_ROOT = app._PKG_ROOT
_VOICE_JS = _ROOT / "static" / "voice.js"
_APP_JS = (_ROOT / "static" / "app.js").read_text(encoding="utf-8")
_SETTINGS_JS = (_ROOT / "static" / "settings.js").read_text(encoding="utf-8")
_SETTINGS_HTML = (_ROOT / "templates" / "settings.html").read_text(encoding="utf-8")
_GCG_HTML = (_ROOT / "templates" / "gcg_gallery.html").read_text(encoding="utf-8")

# A catalog exactly shaped like the sidecar's GET /tts_catalog, with chatterbox UP.
CATALOG_UP = {
    "ok": True,
    "active": "kokoro",
    "engines": {
        "kokoro": {"available": True, "default": "af_heart", "voices": ["af_heart", "af_sky"]},
        "chatterbox": {"available": True, "default": "", "voices": ["custom-head", "lumencore"]},
    },
}


@pytest.fixture()
def heads_dir(tmp_path, monkeypatch):
    """A throwaway heads/ catalog: a LEGACY-flat-voice head and a voiceless head, BOTH carrying a
    cloned reference clip (voice/ref.wav) — i.e. two CUSTOM chatterbox voices on disk."""
    root = tmp_path / "heads"
    (root / "lumencore" / "voice").mkdir(parents=True)
    (root / "sagenode" / "voice").mkdir(parents=True)
    (root / "lumencore" / "head.json").write_text(json.dumps({
        "name": "LumenCore", "slug": "lumencore", "model": "model.glb", "sleeping": "sleeping.glb",
        "voice": "en_US-lessac-medium",                      # LEGACY flat string
        "notes": "keep me", "default_status": "idle",
    }), encoding="utf-8")
    (root / "sagenode" / "head.json").write_text(json.dumps({
        "name": "SageNode", "slug": "sagenode", "model": "model.glb", "voice": "",
    }), encoding="utf-8")
    (root / "lumencore" / "voice" / "ref.wav").write_bytes(b"RIFF" + b"\x00" * 60)
    (root / "sagenode" / "voice" / "ref.wav").write_bytes(b"RIFF" + b"\x00" * 60)
    monkeypatch.setattr(heads, "HEADS", str(root))
    monkeypatch.setattr(heads, "TARGET_ASSIGNMENTS_FILE", str(root / "target_assignments.json"))
    return root


def _head_json(root: Path, slug: str) -> dict:
    return json.loads((root / slug / "head.json").read_text(encoding="utf-8"))


# ------------------------------------------------------- 1. head.json shapes (back-compat)
def test_legacy_flat_voice_upgrades_under_kokoro():
    # The whole back-compat promise: an old flat id has no engine of its own to file it under, so
    # it upgrades under KOKORO (the always-available engine) rather than being silently dropped —
    # if it turns out not to be an installed kokoro voice the gallery says so honestly.
    assert heads.normalize_voice("en_US-lessac-medium") == {"kokoro": "en_US-lessac-medium"}
    assert heads.normalize_voice("  af_heart  ") == {"kokoro": "af_heart"}
    assert heads.normalize_voice("") == {}


def test_legacy_engine_id_pair_upgrades_into_the_map():
    assert heads.normalize_voice({"engine": "chatterbox", "id": "lumencore"}) == {"chatterbox": "lumencore"}
    assert heads.normalize_voice({"engine": "KOKORO", "id": " af_sky "}) == {"kokoro": "af_sky"}
    # an unknown/removed engine (e.g. a pre-TTS-2 "piper" pin) has no real engine to credit either
    # -> same upgrade-under-kokoro rule as the bare flat string, never silently dropped
    assert heads.normalize_voice({"engine": "bogus", "id": "af_heart"}) == {"kokoro": "af_heart"}
    assert heads.normalize_voice({"engine": "", "id": "en_US-lessac-medium"}) == {"kokoro": "en_US-lessac-medium"}
    assert heads.normalize_voice({"engine": "chatterbox", "id": ""}) == {}      # no id -> nothing to keep


def test_new_per_engine_map_round_trips_and_junk_degrades():
    assert heads.normalize_voice({"kokoro": "af_heart", "chatterbox": "lumencore"}) == \
        {"kokoro": "af_heart", "chatterbox": "lumencore"}
    assert heads.normalize_voice({"kokoro": " af_sky ", "piper": "x"}) == {"kokoro": "af_sky"}
    for junk in (None, 7, [], {}, ""):
        assert heads.normalize_voice(junk) == {}


def test_catalog_exposes_the_per_engine_voice_map(heads_dir):
    catalog = heads.load_head_catalog()
    by_id = {h["id"]: h for h in catalog["heads"]}
    assert by_id["lumencore"]["voice"] == {"kokoro": "en_US-lessac-medium"}   # legacy flat -> kokoro
    assert by_id["sagenode"]["voice"] == {}                                   # legacy flat "" -> nothing


def _sidecar_funcs(heads_root: Path):
    """The sidecar's REAL _head_voice/_configured_voices, lifted out of the shipped source and bound
    to a throwaway heads dir. (stt_sidecar itself only imports inside the sidecar venv — house style
    byte-compiles it; these two functions are pure enough to run for real, and they MUST be, because
    the boot warm-up reads head.json and a per-engine voice must not degrade to a junk voice id.)"""
    import ast

    src = (_ROOT / "voice" / "stt_sidecar.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    wanted = {"_head_voice", "_configured_voices"}
    picked = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert {n.name for n in picked} == wanted, "the sidecar lost its head.json voice readers"
    ns = {"json": json, "_HEADS_DIR": heads_root}
    exec(compile(ast.Module(body=picked, type_ignores=[]), "stt_sidecar", "exec"), ns)  # noqa: S102
    return ns


def test_sidecar_warmup_reads_the_per_engine_map_and_both_legacy_shapes(heads_dir):
    fn = _sidecar_funcs(heads_dir)
    heads.set_head_voice("sagenode", "chatterbox", "lumencore")   # sagenode: fresh per-engine map
    # the NEW per-engine map: each engine reads its OWN key
    assert fn["_head_voice"]({"voice": {"kokoro": "af_heart", "chatterbox": "lumencore"}}, "kokoro") == "af_heart"
    assert fn["_head_voice"]({"voice": {"kokoro": "af_heart", "chatterbox": "lumencore"}}, "chatterbox") == "lumencore"
    # the OLDER {"engine","id"} pair: counts only for its own named engine
    assert fn["_head_voice"]({"voice": {"engine": "chatterbox", "id": "lumencore"}}, "chatterbox") == "lumencore"
    assert fn["_head_voice"]({"voice": {"engine": "chatterbox", "id": "lumencore"}}, "kokoro") == ""
    # ...naming NO engine (or an unknown/removed one) upgrades under kokoro, same as a bare flat string
    assert fn["_head_voice"]({"voice": {"engine": "piper", "id": "en_US-lessac-medium"}}, "kokoro") == "en_US-lessac-medium"
    assert fn["_head_voice"]({"voice": {"engine": "piper", "id": "en_US-lessac-medium"}}, "chatterbox") == ""
    # the LEGACY flat string: no engine of its own -> upgrades under kokoro
    assert fn["_head_voice"]({"voice": "en_US-lessac-medium"}, "kokoro") == "en_US-lessac-medium"
    assert fn["_head_voice"]({"voice": "en_US-lessac-medium"}, "chatterbox") == ""
    assert fn["_head_voice"]({"voice": None}, "kokoro") == ""
    # warming KOKORO: lumencore's legacy flat pick upgrades in
    assert fn["_configured_voices"]("kokoro") == ["en_US-lessac-medium"]
    # warming CHATTERBOX: sagenode's fresh assignment
    assert fn["_configured_voices"]("chatterbox") == ["lumencore"]
    assert fn["_configured_voices"]("") == [], "no engine named -> nothing to warm"
    for name in fn["_configured_voices"]("chatterbox"):
        assert "{" not in name and "engine" not in name


# ------------------------------------------------------- 2. the DISK custom-voice inventory (chatterbox)
def test_inventory_enumerates_every_ref_clip_on_disk(heads_dir):
    inv = heads.custom_voice_inventory()
    assert [(v["engine"], v["id"]) for v in inv] == [("chatterbox", "lumencore"), ("chatterbox", "sagenode")]
    by_id = {v["id"]: v for v in inv}
    assert by_id["lumencore"]["label"] == "LumenCore — cloned voice"
    assert by_id["lumencore"]["source"] == "head_animator/heads/lumencore/voice/ref.wav"
    assert by_id["lumencore"]["origin_head"] == "lumencore"
    assert by_id["lumencore"]["bytes"] > 0


def test_inventory_drops_a_deleted_ref_and_kokoro_has_no_disk_customs(heads_dir):
    (heads_dir / "sagenode" / "voice" / "ref.wav").unlink()
    assert heads.custom_voice_ids("chatterbox") == ["lumencore"], "a deleted clip leaves the inventory"
    assert heads.custom_voice_ids("kokoro") == [], "kokoro has no disk-clone mechanism — honestly empty"


def test_catalog_payload_carries_the_inventory(heads_dir):
    catalog = heads.load_head_catalog()
    assert [v["id"] for v in catalog["custom_voices"]] == ["lumencore", "sagenode"]


# ------------------------------------------------------- 2b. validation: chatterbox (disk) vs kokoro (live catalog)
def test_validate_accepts_a_disk_custom_on_chatterbox(heads_dir):
    # ANY head may take ANY custom — and the engine being DOWN is irrelevant: the clip on disk is
    # the verifiable artifact (no catalog is consulted at all).
    assert heads.validate_voice("chatterbox", "sagenode") == {"engine": "chatterbox", "id": "sagenode"}
    assert heads.validate_voice("chatterbox", "lumencore") == {"engine": "chatterbox", "id": "lumencore"}


def test_validate_clears_one_engines_pick(heads_dir):
    assert heads.validate_voice("chatterbox", "") == {"engine": "chatterbox", "id": ""}
    assert heads.validate_voice("kokoro", "") == {"engine": "kokoro", "id": ""}


def test_validate_rejects_an_unknown_chatterbox_voice_with_the_custom_list(heads_dir):
    with pytest.raises(heads.VoiceValidationError) as exc:
        heads.validate_voice("chatterbox", "af_heart")
    assert exc.value.valid == ["lumencore", "sagenode"]


def test_validate_accepts_an_installed_kokoro_voice_from_the_live_catalog():
    assert heads.validate_voice("kokoro", "af_heart", catalog=CATALOG_UP) == {"engine": "kokoro", "id": "af_heart"}
    assert heads.validate_voice("kokoro", "af_sky", catalog=CATALOG_UP) == {"engine": "kokoro", "id": "af_sky"}


def test_validate_rejects_a_kokoro_voice_not_in_the_installed_catalog():
    with pytest.raises(heads.VoiceValidationError) as exc:
        heads.validate_voice("kokoro", "af_nope", catalog=CATALOG_UP)
    assert exc.value.valid == ["af_heart", "af_sky"]


def test_validate_reports_the_kokoro_catalog_being_unreachable_honestly(monkeypatch):
    def boom(url, timeout=None):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(heads.urllib.request, "urlopen", boom)
    with pytest.raises(heads.VoiceValidationError) as exc:
        heads.validate_voice("kokoro", "af_heart")
    assert exc.value.valid == []
    assert "sidecar" in str(exc.value)


def test_validate_rejects_unknown_engine(heads_dir):
    with pytest.raises(heads.VoiceValidationError) as exc:
        heads.validate_voice("festival", "x")
    assert exc.value.valid == ["kokoro", "chatterbox"]   # exactly two engines exist
    with pytest.raises(heads.VoiceValidationError):
        heads.validate_voice("", "af_heart")


def test_fetch_catalog_raises_when_the_sidecar_is_down(monkeypatch):
    def boom(url, timeout=None):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(heads.urllib.request, "urlopen", boom)
    with pytest.raises(Exception):
        heads.fetch_tts_catalog()


# ------------------------------------------------------- 3. the write (per-engine, atomic, non-destructive)
def test_set_head_voice_writes_the_per_engine_map_and_keeps_the_rest(heads_dir):
    head = heads.set_head_voice("lumencore", "chatterbox", "sagenode")
    # lumencore's pre-existing legacy flat pick upgrades under kokoro at the same time (never
    # silently dropped), alongside the new chatterbox assignment.
    expected = {"kokoro": "en_US-lessac-medium", "chatterbox": "sagenode"}
    cfg = _head_json(heads_dir, "lumencore")
    assert cfg["voice"] == expected
    assert cfg["notes"] == "keep me" and cfg["model"] == "model.glb", "the rest of head.json is untouched"
    assert head["voice"] == expected
    assert not list(heads_dir.glob("*/head.json.tmp")), "the atomic write must leave no tmp behind"


def test_set_head_voice_for_one_engine_never_erases_the_others_pick(heads_dir, monkeypatch):
    monkeypatch.setattr(heads, "fetch_tts_catalog", lambda *a, **k: CATALOG_UP)
    heads.set_head_voice("lumencore", "chatterbox", "sagenode")
    heads.set_head_voice("lumencore", "kokoro", "af_heart")
    assert _head_json(heads_dir, "lumencore")["voice"] == {"chatterbox": "sagenode", "kokoro": "af_heart"}
    # switching chatterbox to a DIFFERENT clone leaves kokoro's pick exactly where it was
    heads.set_head_voice("lumencore", "chatterbox", "lumencore")
    assert _head_json(heads_dir, "lumencore")["voice"] == {"chatterbox": "lumencore", "kokoro": "af_heart"}


def test_set_head_voice_can_assign_another_heads_clone(heads_dir):
    # A chatterbox "voice" IS a head slug: sagenode may speak with lumencore's cloned voice.
    heads.set_head_voice("sagenode", "chatterbox", "lumencore")
    assert _head_json(heads_dir, "sagenode")["voice"] == {"chatterbox": "lumencore"}


def test_set_head_voice_clears_one_engine_back_to_default(heads_dir, monkeypatch):
    monkeypatch.setattr(heads, "fetch_tts_catalog", lambda *a, **k: CATALOG_UP)
    heads.set_head_voice("lumencore", "chatterbox", "sagenode")
    heads.set_head_voice("lumencore", "kokoro", "af_heart")
    heads.set_head_voice("lumencore", "chatterbox", "")
    assert _head_json(heads_dir, "lumencore")["voice"] == {"kokoro": "af_heart"}


def test_set_head_voice_rejects_unknown_head_and_never_writes(heads_dir):
    with pytest.raises(ValueError):
        heads.set_head_voice("nope", "chatterbox", "sagenode")
    with pytest.raises(heads.VoiceValidationError):
        heads.set_head_voice("lumencore", "chatterbox", "af_nope")
    assert _head_json(heads_dir, "lumencore")["voice"] == "en_US-lessac-medium", "a rejected pick writes NOTHING"


def test_set_head_voice_refuses_a_path_escape(heads_dir):
    with pytest.raises(ValueError):
        heads.set_head_voice("../../etc", "chatterbox", "sagenode")


# ------------------------------------------------------- 4. the routes (in-process ASGI)
def _req(method: str, path: str, **kw):
    import httpx

    async def _go():
        transport = httpx.ASGITransport(app=app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kw)

    return asyncio.run(_go())


def test_api_assigns_a_chatterbox_custom_with_every_engine_off(heads_dir):
    # THE fixed bug, at the route: no sidecar, no chatterbox server, nothing mocked — a disk
    # custom still assigns (the ref clip is the verifiable artifact) and persists.
    r = _req("POST", "/api/gcg-gallery/heads/lumencore/voice", json={"engine": "chatterbox", "id": "sagenode"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    # the write UPGRADES lumencore's pre-existing legacy flat pick (kokoro) alongside the new one
    expected = {"kokoro": "en_US-lessac-medium", "chatterbox": "sagenode"}
    assert body["head"]["voice"] == expected
    assert _head_json(heads_dir, "lumencore")["voice"] == expected
    # the response carries the WHOLE fresh catalog — including the disk inventory the picker renders
    assert any(h["id"] == "lumencore" for h in body["catalog"]["heads"])
    assert [v["id"] for v in body["catalog"]["custom_voices"]] == ["lumencore", "sagenode"]


def test_api_assigns_a_kokoro_voice_from_the_live_catalog(heads_dir, monkeypatch):
    monkeypatch.setattr(heads, "fetch_tts_catalog", lambda *a, **k: CATALOG_UP)
    r = _req("POST", "/api/gcg-gallery/heads/lumencore/voice", json={"engine": "kokoro", "id": "af_heart"})
    assert r.status_code == 200, r.text
    assert r.json()["head"]["voice"] == {"kokoro": "af_heart"}
    assert _head_json(heads_dir, "lumencore")["voice"] == {"kokoro": "af_heart"}


def test_api_400s_an_unknown_chatterbox_voice_with_the_custom_list(heads_dir):
    r = _req("POST", "/api/gcg-gallery/heads/lumencore/voice", json={"engine": "chatterbox", "id": "af_heart"})
    assert r.status_code == 400
    assert r.json()["valid"] == ["lumencore", "sagenode"]
    assert _head_json(heads_dir, "lumencore")["voice"] == "en_US-lessac-medium"   # untouched


def test_api_400s_an_unknown_kokoro_voice_with_the_installed_list(heads_dir, monkeypatch):
    monkeypatch.setattr(heads, "fetch_tts_catalog", lambda *a, **k: CATALOG_UP)
    r = _req("POST", "/api/gcg-gallery/heads/lumencore/voice", json={"engine": "kokoro", "id": "af_nope"})
    assert r.status_code == 400
    assert r.json()["valid"] == ["af_heart", "af_sky"]
    assert _head_json(heads_dir, "lumencore")["voice"] == "en_US-lessac-medium"


def test_talk_heads_carries_the_per_engine_voice_map(heads_dir, monkeypatch):
    # api.gcg_gallery OWNS _HEADS_DIR since A8 — /api/talk/heads reads it from there, so
    # patching app's re-export would leave the route on the real heads dir (green, testing
    # nothing). app.app is still the ASGI app the request goes through.
    from api import gcg_gallery as gcg_gallery_api
    monkeypatch.setattr(gcg_gallery_api, "_HEADS_DIR", heads_dir)
    heads.set_head_voice("sagenode", "chatterbox", "lumencore")
    d = _req("GET", "/api/talk/heads").json()
    by_slug = {h["slug"]: h for h in d["heads"]}
    # the head the gallery just assigned -> its per-engine map rides to the lane
    assert by_slug["sagenode"]["voices"] == {"chatterbox": "lumencore"}
    # the LEGACY head's flat voice upgrades under kokoro (the always-available engine) on READ,
    # even though nothing has been written back yet — untouched behaviour, honestly carried forward
    assert by_slug["lumencore"]["voices"] == {"kokoro": "en_US-lessac-medium"}


# ------------------------------------------------------- 5. THE PRECEDENCE (executed in node)
# voice.js is the single implementation of the rule (/talk resolves each lane's channel voice with
# it; the gallery renders each head's effective voice with it). So it is RUN here, not grepped: a
# stub window is enough to load the module and call the pure resolver.
_NODE_HARNESS = textwrap.dedent("""
    const fs = require("fs");
    const vm = require("vm");
    // The smallest window voice.js can load against: no fetch/setInterval -> its boot probe is a
    // no-op (it guards on typeof), and nothing here speaks. resolveVoicePick is pure.
    const sandbox = { window: {}, console: console };
    sandbox.window.localStorage = { getItem: function () { return ""; } };
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), sandbox, { filename: "voice.js" });
    const HoloVoice = sandbox.window.HoloVoice;
    if (!HoloVoice || typeof HoloVoice.resolveVoicePick !== "function") {
        throw new Error("voice.js does not export resolveVoicePick");
    }
    const cases = JSON.parse(process.argv[2]);
    const fn = process.argv[3] || "resolveVoicePick";
    console.log(JSON.stringify(cases.map((c) => HoloVoice[fn](c))));
""")


def _resolve(cases: list, fn: str = "resolveVoicePick") -> list:
    """Run voice.js's REAL resolveVoicePick over these picks (node), returning what /speak would get."""
    if shutil.which("node") is None:
        pytest.skip("node is not installed on this machine — it runs the browser module "
                    "(install nodejs, or the hermes agent CLI, which brings one)")
    node = subprocess.run(
        ["node", "-e", _NODE_HARNESS, "--", str(_VOICE_JS), json.dumps(cases), fn],
        capture_output=True, text=True, timeout=60,
     encoding="utf-8")
    assert node.returncode == 0, node.stderr
    return json.loads(node.stdout)


def _matrix():
    return [
        # (name, pick, expected engine, expected voice)
        ("no picks at all -> the active engine's own default",
         {"engine": "kokoro", "voices": {}}, "kokoro", ""),
        ("kokoro active, head has a kokoro pick -> it rides",
         {"engine": "kokoro", "voices": {"kokoro": "af_heart"}}, "kokoro", "af_heart"),
        ("kokoro active, head's ONLY pick is for chatterbox -> ignored, kokoro default",
         {"engine": "kokoro", "voices": {"chatterbox": "custom-head"}}, "kokoro", ""),
        ("chatterbox active, head has a chatterbox pick (and unrelated kokoro pick) -> it rides",
         {"engine": "chatterbox", "voices": {"chatterbox": "custom-head", "kokoro": "af_heart"}},
         "chatterbox", "custom-head"),
        ("switch back to kokoro -> its OWN pick is untouched by the chatterbox one",
         {"engine": "kokoro", "voices": {"chatterbox": "custom-head", "kokoro": "af_heart"}},
         "kokoro", "af_heart"),
        ("no active engine given -> no voice either (defensive; callers always supply one)",
         {"engine": "", "voices": {"kokoro": "af_heart"}}, "", ""),
    ]


def test_precedence_matrix_executed_in_the_browser_module():
    cases = _matrix()
    got = _resolve([c[1] for c in cases])
    for (name, _pick, engine, voice), out in zip(cases, got):
        assert out["engine"] == engine, name
        assert out["voice"] == voice, name


def test_precedence_is_the_same_function_the_gallery_shows():
    # Contract 3/5: the gallery's voice-truth line + picker come from voice.js's resolver, not a
    # second copy of the rule living in app.js.
    assert "HoloVoice.resolveVoicePick" in _APP_JS
    assert "HoloVoice.globalVoicePick" in _APP_JS
    assert 'src="/static/voice.js' in _GCG_HTML, "the gallery must load the module that owns the rule"
    # ...and app.js must not re-implement the rule: no second reading of the Settings key, and the
    # global VOICE override is gone entirely (never even read, let alone acted on).
    assert "holo_tts_engine" not in _APP_JS
    assert "holo_tts_voice" not in _APP_JS
    # the engine is SERVER-owned (2026-10-30): voice.js reads it from the heads API, never storage
    vj = _VOICE_JS.read_text(encoding="utf-8")
    assert 'fetch("/api/heads/voice_settings"' in vj
    code = re.sub(r"(?m)//.*$", "", vj)          # comments may NAME the retired key; code may not
    assert "localStorage" not in code and "holo_tts_engine" not in code


def test_global_engine_comes_from_the_server_payload_executed():
    # globalVoicePick(settings) takes the /api/heads/voice_settings payload; an unknown/absent engine
    # is "" (the gallery then says "unknown" — it never guesses kokoro).
    got = _resolve([{"ok": True, "tts_engine": "chatterbox"}, {"ok": True, "tts_engine": "kokoro"},
                    {"ok": True, "tts_engine": "piper"}, {}, None], fn="globalVoicePick")
    assert [g["engine"] for g in got] == ["chatterbox", "kokoro", "", "", ""]


def test_browser_conversation_code_is_gone_from_voice_js():
    # the retired browser HologramChat's playback / mic / probe code must not linger in the module
    vj = re.sub(r"(?m)//.*$", "", _VOICE_JS.read_text(encoding="utf-8"))   # code, not comments
    for gone in ("function speakSidecar", "createMic", "speechSynthesis", "probeTts", "/speak",
                 "getUserMedia", "/transcribe", "matchStop"):
        assert gone not in vj, gone


# ------------------------------------------------------- 6. the gallery tells the desktop app's story
# (speakSidecar and the /talk lanes' voiceForHead retired on 2026-10-30 with the browser HologramChat;
# the desktop app resolves the same per-engine map — pinned in heads/tests.)
def test_gallery_picker_follows_the_settings_engine():
    gcg = _APP_JS[_APP_JS.find("function startGcgGallery"):]
    assert "/tts_catalog" in gcg, "the gallery reads the SAME live availability as Settings"
    assert "/api/gcg-gallery/heads/" in gcg and "/voice" in gcg
    # chatterbox lists the server's DISK inventory; kokoro lists the SAME /tts_catalog fetch's
    # full installed voice list — two different sources for two engines that own voices differently.
    assert "custom_voices" in gcg
    assert "kokoroVoices" in gcg
    assert "Engine default" in gcg                              # the visible-default row (never silent)
    assert "BROKEN: voice file missing" in gcg                  # deleted chatterbox ref: honesty
    assert "not in the installed catalog right now" in gcg       # stale kokoro pick: honesty
    assert "gcg-voice-truth" in gcg and "settingsEngine" in gcg
    assert 'el("div", "gcg-voice-effective"' not in gcg
    assert 'href = "/settings"' in gcg                          # ...and it links to the page that owns the engine
    # the engine is the SERVER value, re-read while the page is open (Station/Settings changes show)
    # (capacity card 2: an awaited 5 s poll — the next re-read waits for the previous answer)
    assert "loadVoiceSettings" in gcg and "awaitedEvery(pollVoiceSettings, 5000)" in gcg
    assert 'addEventListener("storage"' not in gcg, "no browser-storage engine any more"
    # Chatterbox comes and goes while the page is open: the poll re-reads it, and says why it is down
    poll = gcg[gcg.index("async function pollVoiceSettings()"):gcg.index("// Load failures are VISIBLE")]
    assert "await refreshTtsCatalog()" in poll and "await refreshChatterboxState()" in poll
    assert "voiceStateKey() !== before" in poll
    assert 'fetch("/api/voice/engines"' in gcg
    assert "installed but not started" in gcg and "offers Install / Start" not in gcg
    # chatterbox with no clone is a setup state, never an "engine default" voice
    assert "Chatterbox has no default voice" in gcg
    # no Auto / masking-override story survives anywhere in the picker
    assert "overridden" not in gcg and "masking" not in gcg and "OVERRIDING" not in gcg


def test_card_states_facts_not_capabilities():
    gcg = _APP_JS[_APP_JS.find("function startGcgGallery"):]
    # the FACT badge replaced the "Selectable for …" noise
    assert "Selected as coding agent" in gcg and "Selected as local-LLM" in gcg
    assert "Selectable for" not in gcg and "Unavailable for" not in gcg
    # no mesh jargon anywhere on the card face (labels come from the server catalog)
    assert "Insert default mesh" not in _APP_JS and "Insert sleeping mesh" not in _APP_JS
    assert heads.HEAD_ASSETS[0][1] == "Default head" and heads.HEAD_ASSETS[1][1] == "Sleeping head"
    # technical prose is behind a collapsed detail, and each asset chip carries its action
    assert "gcg-head-details" in gcg and "gcg-asset-group" in gcg


def test_settings_is_engine_only_with_no_auto_option():
    assert 'href="/gcg-gallery"' in _SETTINGS_HTML, "Settings must link to where per-head voices are set"
    assert "set per head, per engine, on the HGC Gallery" in _SETTINGS_HTML
    # the global voice select + the masking banner placeholder are both GONE
    assert 'id="tts-voice"' not in _SETTINGS_HTML
    assert 'id="tts-heads-note"' not in _SETTINGS_HTML
    assert "overrides them all" not in _SETTINGS_HTML
    start = _SETTINGS_HTML.find('id="tts-engine"')
    engine_block = _SETTINGS_HTML[start:_SETTINGS_HTML.find("</select>", start)]
    assert engine_block.count("<option") == 2, "exactly two engines — no Auto"
    assert 'value="kokoro"' in engine_block and 'value="chatterbox"' in engine_block
    assert 'value=""' not in engine_block


def test_settings_keeps_no_browser_side_engine_and_retires_the_old_keys():
    """The engine is server-owned now: the old holo_tts_engine / holo_tts_voice keys are
    imported once (engine) or dropped (voice), never read as a live setting."""
    assert "function normTtsEngine" not in _SETTINGS_JS
    assert "localStorage.setItem" not in _SETTINGS_JS.split("HologramChat — speech settings")[1] \
        .split("Crew Train defaults")[0]
    assert '"holo_tts_voice"' in _SETTINGS_JS        # listed only to be removed
    assert "getItem(TTS_VOICE_KEY" not in _SETTINGS_JS
    assert "holo_legacy_import" in _SETTINGS_JS


def test_no_second_voice_inventory_anywhere():
    # The only voice lists in the browser come from /tts_catalog. A hardcoded voice id in the UI code
    # would rot the moment a voice is installed/removed — that is the trap this feature must not set.
    for src in (_APP_JS, _SETTINGS_JS):
        assert "af_heart" not in src and "en_US-lessac" not in src

#!/usr/bin/env python3
"""LumenCore heads — manage per-head ("node") folders for the talking avatar.

Each head lives in  recon/heads/<slug>/  with a consistent layout:
    head.json      config (name, model, sleeping, tongue, default_status)
    model.glb      the main talking head file (mouth half-open)  <- drop yours here
    sleeping.glb   the sleeping / long_idle head file (optional)  <- drop yours here
    README.md      drop-in instructions

Usage:
    python heads.py create <name...>     e.g.  python heads.py create sage node
    python heads.py list
    python heads.py path <name>          # print the folder path (for scripts)
"""
import sys, os, json, re, datetime, tempfile, threading, urllib.parse, urllib.request

ROOT  = os.path.dirname(os.path.abspath(__file__))
# `python heads.py` and the switch_*_head.py scripts start in this folder, where the package root is
# not on the path. Appended, not inserted: `heads` must stay this file, not the sibling heads/ package.
_PKG_ROOT = os.path.dirname(ROOT)
if _PKG_ROOT not in sys.path:
    sys.path.append(_PKG_ROOT)
from common import atomic as _atomic   # noqa: E402  (needs the sys.path append)

HEADS = os.path.join(ROOT, "heads")
TARGET_ASSIGNMENTS_FILE = os.path.join(HEADS, "target_assignments.json")

# The ONE voice inventory (design contract 5): the V2 sidecar's /tts_catalog (:8178), which enumerates
# what actually exists (kokoro's full installed voice list; chatterbox's live availability). Nothing
# here keeps a second list. Chatterbox's ASSIGNABLE voices are a separate, durable thing: the disk
# clones under heads/*/voice/ref.wav (custom_voice_inventory) — real whether or not its GPU server
# happens to be up. A head's own pick lives in head.json's per-engine voice map (normalize_voice);
# an engine with no entry there speaks its own default.
# Default is V2 :8178 — never V1 :8078 (TTS_SIDECAR_URL is scrubbed from panes, so absence is normal).
TTS_SIDECAR_URL = os.environ.get("TTS_SIDECAR_URL", "http://127.0.0.1:8178")
VOICE_ENGINES = ("kokoro", "chatterbox")

HOLOCHAT_TARGETS = (
    {"id": "cli", "label": "CLI/coding-agent target"},
    {"id": "local_llm", "label": "Local-LLM target"},
)
TARGET_IDS = {target["id"] for target in HOLOCHAT_TARGETS}
DEFAULT_TARGET_HEADS = {
    "cli": "lumencore",
    "local_llm": "sagenode",
}

HEAD_ASSETS = (
    ("model", "Default head", "model.glb"),
    ("sleeping", "Sleeping head", "sleeping.glb"),
    ("preview", "Preview image", "preview.png"),
)

HEAD_FILE_EXTS = {".glb", ".gltf"}

#: Serialises every read-modify-write of a head.json (asset upload, voice assignment), so one
#: change can never overwrite another made while a large mesh was being written (GCG-03).
_HEAD_JSON_LOCK = threading.RLock()
PREVIEW_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_HEAD_FILE_BYTES = 180 * 1024 * 1024
MAX_PREVIEW_BYTES = 16 * 1024 * 1024

def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "untitled"

def _head_slugs(head_ids=None):
    if head_ids is not None:
        slugs = [slugify(str(s)) for s in head_ids if str(s or "").strip()]
    elif os.path.isdir(HEADS):
        slugs = sorted(
            slug for slug in os.listdir(HEADS)
            if os.path.isfile(os.path.join(HEADS, slug, "head.json"))
        )
    else:
        slugs = []
    if "lumencore" in slugs:
        slugs = ["lumencore"] + [slug for slug in slugs if slug != "lumencore"]
    return slugs

def head_folder(head_id):
    """The ONE head identity: the head's real folder name under HEADS.

    The catalog id, the target assignments and every write resolve through here, so they cannot
    disagree. (They used to: the catalog used slugify(head.json slug), assignments used the raw
    folder name and writes used HEADS/slugify(id) — a folder like "custom_head" failed every save
    with "unknown head", and a copied folder showed up under the original head's id.) An exact
    folder name wins; a slugified spelling ("custom-head") still finds its folder so ids saved
    before this change keep working. Returns "" for an unknown head."""
    raw = str(head_id or "").strip()
    if not raw:
        return ""
    names = _head_slugs()
    if raw in names:
        return raw
    want = slugify(raw)
    return next((n for n in names if slugify(n) == want), "")

def _read_json_file(path, fallback):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else fallback
    except FileNotFoundError:
        return fallback
    except Exception:
        return fallback

def _write_json_file(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    _atomic.replace(tmp, path)

def load_target_assignments():
    """Return persisted target -> head defaults, repaired against current catalog."""
    slugs = _head_slugs()
    valid = set(slugs)
    raw = _read_json_file(TARGET_ASSIGNMENTS_FILE, {})
    assignments, used = {}, set()
    for target in HOLOCHAT_TARGETS:
        target_id = target["id"]
        head_id = head_folder(raw.get(target_id) or DEFAULT_TARGET_HEADS.get(target_id) or "")
        if head_id not in valid or head_id in used:
            head_id = ""
        if not head_id:
            head_id = next((slug for slug in slugs if slug not in used), "")
        assignments[target_id] = head_id
        if head_id:
            used.add(head_id)
    return assignments

def set_target_head(target_id, head_slug):
    """Persist a target's leading/default head and swap if another target has it."""
    target_id = str(target_id or "").strip()
    if target_id not in TARGET_IDS:
        raise ValueError("target must be cli or local_llm")
    head_id = head_folder(head_slug)
    if not head_id:
        raise ValueError("unknown head")
    assignments = load_target_assignments()
    current_head = assignments.get(target_id, "")
    other_target = next(
        (tid for tid, assigned in assignments.items() if tid != target_id and assigned == head_id),
        "",
    )
    assignments[target_id] = head_id
    if other_target and current_head:
        assignments[other_target] = current_head
    _write_json_file(TARGET_ASSIGNMENTS_FILE, assignments)
    return load_head_catalog()

def normalize_voice(raw):
    """A head's voice assignment as the PER-ENGINE map {"kokoro": "<id>", "chatterbox": "<id>"} —
    an engine absent from the map (or mapped to "") speaks that engine's own default voice.

    BACK-COMPAT: two older shapes still load and UPGRADE — never silently dropped. A flat string
    was an engine-UNSPECIFIED voice id (from before per-head assignment existed at all), and the
    older structured {"engine", "id"} pair could likewise name NO engine, or one that no longer
    exists (e.g. a pre-TTS-2 "piper" pin). None of those have a real engine to file the id under,
    so they upgrade under KOKORO — the always-available engine (the same one a stored ""/"auto"
    Settings pick migrates to) — rather than being discarded; if the id turns out not to be an
    installed kokoro voice the gallery says so honestly instead of guessing at a foreign engine.
    A pair naming a CURRENT engine upgrades under that engine, unchanged. Anything unusable (None,
    numbers, an empty id, junk) degrades to {} — never an exception, because this runs on every
    catalog render. The result is written back on the next save (set_head_voice), so a head
    touched once carries the map shape from then on.
    """
    if isinstance(raw, str):
        voice_id = raw.strip()
        return {"kokoro": voice_id} if voice_id else {}
    if isinstance(raw, dict):
        if "engine" in raw or "id" in raw:
            engine = raw.get("engine")
            engine = engine.strip().lower() if isinstance(engine, str) else ""
            voice_id = raw.get("id")
            voice_id = voice_id.strip() if isinstance(voice_id, str) else ""
            if not voice_id:
                return {}
            return {engine: voice_id} if engine in VOICE_ENGINES else {"kokoro": voice_id}
        out = {}
        for engine in VOICE_ENGINES:
            voice_id = raw.get(engine)
            if isinstance(voice_id, str) and voice_id.strip():
                out[engine] = voice_id.strip()
        return out
    return {}


def fetch_tts_catalog(url=None, timeout=3):
    """GET the sidecar's /tts_catalog — the live WHAT-CAN-SPEAK-RIGHT-NOW inventory (engine up,
    voices it offers this minute). Chatterbox assignments validate against the DURABLE DISK
    inventory instead (below), so for chatterbox this is an observability/UI feed, not a write
    gate; kokoro has no disk inventory, so its assignments validate against THIS live catalog."""
    base = (url or TTS_SIDECAR_URL).rstrip("/")
    with urllib.request.urlopen(base + "/tts_catalog", timeout=timeout) as resp:
        data = json.loads(resp.read() or b"{}")
    if not isinstance(data, dict) or not data.get("ok"):
        raise ValueError("voice catalog unavailable")
    return data


def catalog_voices(catalog, engine):
    """The voice ids `engine` really offers right now, per the sidecar's catalog."""
    engines = (catalog or {}).get("engines") or {}
    entry = engines.get(engine) or {}
    return [v for v in (entry.get("voices") or []) if isinstance(v, str)]


def custom_voice_inventory(head_ids=None):
    """Every operator-added CUSTOM voice, enumerated from DISK — the durable inventory the gallery
    picker and assignment validation share (operator ruling 2026-07-16: the gallery offers CUSTOM
    voices only, and every custom found must be offered, engine up or not).

    Today's customs are chatterbox clones: ``heads/<slug>/voice/ref.wav`` — a reference clip the
    :8095 server can speak as. ANY head may be assigned ANY of them (the server resolves the slug;
    it never checks which head asked). Kokoro has no custom-voice mechanism yet, so it contributes
    nothing — the picker says that honestly instead of padding the list with stock voices.
    Whether a custom is speakable RIGHT NOW (server up?) is availability, not existence — the UI
    reads that dimension live from /tts_catalog; this list is what EXISTS on disk."""
    out = []
    for slug in _head_slugs(head_ids):
        ref = os.path.join(HEADS, slug, "voice", "ref.wav")
        if not os.path.isfile(ref):
            continue
        try:
            name = str(_read_config(os.path.join(HEADS, slug)).get("name") or slug)
        except Exception:
            name = slug
        out.append({
            "engine": "chatterbox",
            "id": slug,
            "label": name + " — cloned voice",
            "origin_head": slug,
            "source": f"head_animator/heads/{slug}/voice/ref.wav",
            "bytes": os.path.getsize(ref),
        })
    return out


def custom_voice_ids(engine, inventory=None):
    """The custom voice ids ``engine`` owns, per the disk inventory."""
    inv = custom_voice_inventory() if inventory is None else inventory
    return [v["id"] for v in inv if v.get("engine") == engine]


class VoiceValidationError(ValueError):
    """An engine/voice pick that is not in the live catalog. Carries the VALID list so the API can
    hand the caller the truth instead of a bare 'no' (goal: unknown = 400 with the valid list)."""

    def __init__(self, message, engine="", valid=None):
        super().__init__(message)
        self.engine = engine
        self.valid = list(valid or [])


def validate_voice(engine, voice_id, inventory=None, catalog=None):
    """Check an engine + voice_id assignment. Returns the clean {"engine", "id"} pair (an empty id
    clears THAT engine's pick back to its own default — it never touches the other engine's pick,
    which lives under its own key in head.json's per-engine map).

    The two engines validate against DIFFERENT inventories, because they own voices differently:
      * chatterbox — the DURABLE DISK custom inventory (heads/*/voice/ref.wav). A clone is a real,
        verifiable artifact whether or not :8095 (its GPU server) happens to be up right now, so
        disk is the source of truth (the old live-catalog gate is exactly what made a disk clone
        invisible/unassignable whenever the server was down).
      * kokoro — has no disk-clone mechanism; its assignable voices ARE the FULL installed catalog,
        read live from the sidecar's /tts_catalog (the same source Settings and the gallery use).
        Kokoro is the always-available engine, so the sidecar being unreachable IS the outage the
        error should name.
    """
    engine = engine.strip().lower() if isinstance(engine, str) else ""
    voice_id = voice_id.strip() if isinstance(voice_id, str) else ""
    if engine not in VOICE_ENGINES:
        raise VoiceValidationError(
            "unknown engine %r — pick one of: %s" % (engine, ", ".join(VOICE_ENGINES)),
            engine="", valid=list(VOICE_ENGINES))
    if not voice_id:
        return {"engine": engine, "id": ""}      # cleared: this engine's own default
    if engine == "chatterbox":
        valid = custom_voice_ids("chatterbox", inventory)
        kind = "custom"
    else:
        try:
            cat = catalog if catalog is not None else fetch_tts_catalog()
        except Exception:
            raise VoiceValidationError(
                "kokoro's voice catalog is unreachable (the :8078 voice sidecar is down) — try "
                "again once it is up", engine="kokoro", valid=[])
        valid = catalog_voices(cat, "kokoro")
        kind = "installed"
    if voice_id not in valid:
        detail = ("%s has no %s voices available" % (engine, kind) if not valid
                  else "%s %s voices: %s" % (engine, kind, ", ".join(valid)))
        raise VoiceValidationError("unknown %s %s voice %r — %s" % (engine, kind, voice_id, detail),
                                   engine=engine, valid=valid)
    return {"engine": engine, "id": voice_id}


def set_head_voice(slug, engine, voice_id, inventory=None, catalog=None):
    """Assign (or clear) a head's speaking voice FOR ONE ENGINE: validate, then merge that single
    engine's key into the head's per-engine voice map and write head.json ATOMICALLY (tmp +
    os.replace — a torn head.json would break the head's head files too, not just its voice).
    The OTHER engine's pick is untouched, so switching Settings' engine back and forth never loses
    it. Returns the head's fresh catalog entry."""
    head_id = head_folder(slug)
    folder = os.path.realpath(os.path.join(HEADS, head_id))
    root = os.path.realpath(HEADS)
    if not head_id or not (folder == root or folder.startswith(root + os.sep)):
        raise ValueError("invalid head id")
    if not os.path.isfile(os.path.join(folder, "head.json")):
        raise ValueError("unknown head")
    voice = validate_voice(engine, voice_id, inventory, catalog)
    with _HEAD_JSON_LOCK:
        config = _read_config(folder)
        voices = normalize_voice(config.get("voice"))
        if voice["id"]:
            voices[voice["engine"]] = voice["id"]
        else:
            voices.pop(voice["engine"], None)
        config["voice"] = voices
        _write_json_file(os.path.join(folder, "head.json"), config)
    return _catalog_head(head_id, load_target_assignments())


def _asset(folder, slug, config, key, label, default_name):
    configured = str(config.get(key) or default_name)
    filename = os.path.basename(configured) or default_name
    path = os.path.join(folder, filename)
    exists = os.path.isfile(path)
    return {
        "key": key,
        "label": label,
        "file": filename,
        "exists": exists,
        "bytes": os.path.getsize(path) if exists else 0,
        # quoted: a '#', '?' or '%' in a stored name used to cut the URL short (GCG-05)
        "url": f"/head_animator/heads/{slug}/{urllib.parse.quote(filename)}" if exists else "",
    }

def _catalog_head(slug, assignments=None):
    folder = os.path.join(HEADS, slug)
    cfg_path = os.path.join(folder, "head.json")
    with open(cfg_path, "r", encoding="utf-8") as fh:
        config = json.load(fh)
    head_id = slug          # the folder name — see head_folder(); never head.json's own "slug"
    assets = {
        key: _asset(folder, slug, config, key, label, default_name)
        for key, label, default_name in HEAD_ASSETS
    }
    assignments = assignments or {}
    assigned_to = [
        target_id for target_id, assigned in assignments.items()
        if assigned == head_id
    ]
    return {
        "id": head_id,
        "name": str(config.get("name") or head_id),
        "slug": head_id,
        "placeholder": bool(config.get("placeholder")),
        "created": config.get("created"),
        "default_status": config.get("default_status"),
        "tongue_color": config.get("tongue_color"),
        # The head's OWN speaking voice, PER ENGINE: {"kokoro": "<id>", "chatterbox": "<id>"} — an
        # absent/empty engine key speaks that engine's own default. A legacy shape (flat string or
        # the older flat {engine,id} pair) normalizes into this map (normalize_voice) so old heads
        # keep loading; the gallery renders the head's pick for whichever engine Settings has active.
        "voice": normalize_voice(config.get("voice")),
        "notes": config.get("notes"),
        "directory": f"head_animator/heads/{slug}",
        "assets": assets,
        "preview_url": assets.get("preview", {}).get("url", ""),
        "assigned_to": assigned_to,
        "selectable_for": [
            {**target, "selectable": True}
            for target in HOLOCHAT_TARGETS
        ],
    }

def load_head_catalog(head_ids=None):
    """Return read-only HoloChat avatar catalog metadata for Gallery."""
    heads, errors = [], []
    assignments = load_target_assignments()
    for slug in _head_slugs(head_ids):
        try:
            heads.append(_catalog_head(slug, assignments))
        except Exception as exc:
            errors.append({"id": slug, "error": str(exc)})
    return {
        "ok": True,
        "section_title": "HoloChat Avatars",
        "catalog_root": "head_animator/heads",
        "targets": list(HOLOCHAT_TARGETS),
        # The DISK custom-voice inventory (custom-only ruling): what the gallery picker offers and
        # what assignments validate against. Always the FULL scan — any head may use any custom.
        "custom_voices": custom_voice_inventory(),
        "assignments": assignments,
        "leading": [
            {"target": target, "head_id": assignments.get(target["id"], "")}
            for target in HOLOCHAT_TARGETS
        ],
        "heads": heads,
        "errors": errors,
    }

def _safe_filename(name, fallback):
    base = os.path.basename(str(name or "").strip()) or fallback
    if not base or base in (".", "..") or "/" in base or "\\" in base or "\x00" in base:
        return fallback
    if ".." in base:
        return fallback
    # URL-safe on disk (GCG-05): '#', '?', '%', spaces and the like become '_', so the URL the
    # catalog hands out is the file's real name and the avatar can load it.
    stem, ext = os.path.splitext(base)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or os.path.splitext(fallback)[0]
    ext = re.sub(r"[^A-Za-z0-9.]+", "", ext)
    return stem + ext

def _read_config(folder):
    path = os.path.join(folder, "head.json")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)

def _write_config(folder, config):
    # temp + os.replace: a reader never sees a torn / empty head.json (GCG-03)
    _write_json_file(os.path.join(folder, "head.json"), config)


def _looks_like_head_file(blob, ext):
    """A .glb starts with the binary glTF magic; a .gltf is a JSON document."""
    if ext == ".glb":
        return blob[:4] == b"glTF"
    head = blob[:64].lstrip()
    return head[:1] == b"{"


def _write_temp(folder, blob):
    """Write an upload under a hidden temp name in ``folder``; the caller renames it into place, so
    a failed or interrupted upload never leaves a half-written mesh where a working one was."""
    fd, tmp = tempfile.mkstemp(prefix=".upload.", dir=folder)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return tmp


def _unshared_mesh_name(config, kind, wanted):
    """``wanted``, unless the OTHER mesh slot or the preview already uses that file (GCG-02: a
    sleeping upload named model.glb used to overwrite the default mesh in place) — then the
    slot's own prefix is added (``sleeping-model.glb``, ``sleeping-2-model.glb`` …)."""
    other = "sleeping" if kind == "model" else "model"
    taken = {os.path.basename(str(config.get(other) or (other + ".glb"))),
             os.path.basename(str(config.get("preview") or "preview.png"))}
    if wanted not in taken:
        return wanted
    name, n = "%s-%s" % (kind, wanted), 2
    while name in taken:
        name, n = "%s-%d-%s" % (kind, n, wanted), n + 1
    return name

def upload_head_asset(slug, kind, data, filename=""):
    """Store a GCG Gallery head asset and update head.json.

    This is the write surface for HologramChat/GCG heads. app.py stays read-only
    and delegates here, like the CLI Gallery delegates to gallery_store.
    """
    head_id = head_folder(slug)
    if not head_id:
        raise ValueError("unknown head")
    folder = os.path.realpath(os.path.join(HEADS, head_id))
    root = os.path.realpath(HEADS)
    if not (folder == root or folder.startswith(root + os.sep)):
        raise ValueError("head path escapes catalog")
    if not os.path.isfile(os.path.join(folder, "head.json")):
        raise ValueError("unknown head")
    asset_kind = str(kind or "").strip().lower()
    config = _read_config(folder)
    blob = bytes(data or b"")
    if not blob:
        raise ValueError("empty upload")

    if asset_kind in ("model", "sleeping"):
        fallback = str(config.get(asset_kind) or ("model.glb" if asset_kind == "model" else "sleeping.glb"))
        dest_name = _safe_filename(filename, fallback)
        ext = os.path.splitext(dest_name)[1].lower()
        if ext not in HEAD_FILE_EXTS:
            raise ValueError("head file must be .glb or .gltf")   # user-visible: plain words only
        if len(blob) > MAX_HEAD_FILE_BYTES:
            raise ValueError("head file upload too large")
        if not _looks_like_head_file(blob, ext):
            raise ValueError("that file is not a %s head model" % ext)
    elif asset_kind == "preview":
        raw = _safe_filename(filename, "preview.png")
        ext = os.path.splitext(raw)[1].lower() or ".png"
        if ext not in PREVIEW_EXTS:
            raise ValueError("preview must be .png, .jpg, .jpeg, or .webp")
        if len(blob) > MAX_PREVIEW_BYTES:
            raise ValueError("preview upload too large")
        dest_name = "preview" + ext
    else:
        raise ValueError("kind must be model, sleeping, or preview")

    # The bytes land under a temp name first (no lock held for the possibly minutes-long write);
    # the final name, the rename onto it and the head.json update then happen as ONE locked step
    # against a FRESH head.json, so a voice pick or another upload made meanwhile survives
    # (GCG-03) and two uploads can never land both mesh slots on one file (GCG-02).
    tmp = _write_temp(folder, blob)
    try:
        with _HEAD_JSON_LOCK:
            config = _read_config(folder)
            if asset_kind in ("model", "sleeping"):
                dest_name = _unshared_mesh_name(config, asset_kind, dest_name)
            dest = os.path.realpath(os.path.join(folder, dest_name))
            if not dest.startswith(folder + os.sep):
                raise ValueError("asset path escapes head folder")
            _atomic.replace(tmp, dest)
            tmp = None
            config[asset_kind] = dest_name
            _write_config(folder, config)
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return _catalog_head(head_id, load_target_assignments())

def create(parts):
    # name = the args joined; a trailing "node" is the entity word, not the name → drop it
    if parts and parts[-1].lower() == "node":
        parts = parts[:-1]
    name = " ".join(parts).strip()
    if not name:
        print("usage: heads.py create <name>   (e.g. create sage node)"); return
    slug = slugify(name)
    d = os.path.join(HEADS, slug)
    if os.path.exists(d):
        print(f"head '{slug}' already exists → {d}"); return
    os.makedirs(d)
    cfg = {
        "name": name,
        "slug": slug,
        "created": datetime.date.today().isoformat(),
        "model": "model.glb",          # main talking head file (mouth half-open)
        "sleeping": "sleeping.glb",     # sleeping / long_idle head file (optional)
        "tongue_color": None,
        "default_status": "idle",       # observatory terms: idle / thinking / working / long_idle
        "notes": "drop model.glb (mouth half-open) + sleeping.glb (sleeping/long_idle, optional)",
    }
    json.dump(cfg, open(os.path.join(d, "head.json"), "w"), indent=2)
    open(os.path.join(d, "README.md"), "w").write(
        f"# {name} — talking head\n\n"
        f"Drop the head files in this folder:\n"
        f"- `model.glb` — main talking head (mouth half-open)\n"
        f"- `sleeping.glb` — sleeping / **long_idle** head (optional; avatar falls back to motion if absent)\n\n"
        f"Settings live in `head.json`. Load `model.glb` into the avatar via Settings → Load model.\n"
        f"State names use the observatory's words (`long_idle`, not `sleeping`) — see `head.json`.\n"
    )
    print(f"created '{name}'  →  heads/{slug}/   (head.json + README; now drop model.glb + sleeping.glb)")

def list_heads():
    if not os.path.isdir(HEADS) or not os.listdir(HEADS):
        print("no heads yet — make one:  python heads.py create <name>"); return
    for slug in sorted(os.listdir(HEADS)):
        j = os.path.join(HEADS, slug, "head.json")
        if not os.path.isfile(j):
            continue
        c = json.load(open(j))
        mark = lambda f: "✓" if os.path.isfile(os.path.join(HEADS, slug, f)) else "·"
        model = os.path.basename(str(c.get("model") or "model.glb"))
        sleeping = os.path.basename(str(c.get("sleeping") or "sleeping.glb"))
        print(f"  {c['name']:18s} [{slug}]   model {mark(model)}   sleeping {mark(sleeping)}")

def path(parts):
    print(os.path.join(HEADS, slugify(" ".join(parts))))

if __name__ == "__main__":
    a = sys.argv[1:]
    if   a and a[0] == "create": create(a[1:])
    elif a and a[0] == "list":   list_heads()
    elif a and a[0] == "path":   path(a[1:])
    else: print(__doc__)

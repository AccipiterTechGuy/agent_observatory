"""train_store — the Crew Train board's WRITE surface (phase T1).

The agent_observatory service core (``app.py`` + ``observatory/``) is a strictly
read-only observer: a startup self-check + the test suite refuse ANY filesystem
mutation there. The Crew Train board needs to *persist* spec cards (create, edit,
drag between columns), so — exactly like ``research_store`` is the Research
editor's write surface and ``gallery_store`` is the Gallery's — every mutating
operation lives HERE, in a sibling module the read-only self-check never scans.

``app.py``'s ``/api/train/*`` routes only VALIDATE + delegate: they check the
payload, jail the slug with :func:`valid_slug` (the SAME ``_SLUG_RE`` discipline
as ``Local_AI_Chat/stamps.py``), and call into this module. This module
owns all path math and does atomic writes; it is the one auditable place the Crew
Train page is allowed to touch the filesystem.

STORAGE LAYOUT (under ``train/`` beside this file, override with
``OBSERVATORY_TRAIN_DIR``):
  ``train/cards/<slug>.json``  — one JSON file per card (slug jailed).
  ``train/board.json``         — board-level flags (``maiden_departure_played``, ``lanes``).
  ``train/agent_config.json``  — the per-agent setup-command config that drives
                                 each card's resolved "launch sequence" display.
                                 This is a VERSIONED placeholder in T1; the T2
                                 ``conveyor_engine/`` will own the real one.

T1 is the PAGE ONLY — this store persists cards and reads the config; it NEVER
spawns a pane, calls crewctl, or drives an agent. The status-specific fields
(``crew_id``/``verdict``/``merge_hash``) and ``maiden_departure_played`` are
carried so the UI can render them, but nothing in T1 sets them from a real crew.
"""
from __future__ import annotations

import functools
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from common import atomic as _atomic   # os.replace, retried while a reader holds the file (Windows)
from common import repo_path as _rp

class _BoardLock:
    """ONE board mutation at a time — across THREADS and across PROCESSES. Re-entrant.

    With lanes, two lane threads can move cards in the same instant (two departures in one
    tick), and a move re-numbers whole columns from a fresh read — two interleaved
    read-modify-writes would write back a STALE status for a card the other thread just moved.
    And a ``python -m conveyor_engine --live`` driver is another PROCESS on the same board: its
    claim of a card (re-read → lane lock naming the card) must not interleave with the
    observatory moving that card or claiming it for another lane (audit rework #3 — a
    thread-only lock let both processes claim one card on two lanes).

    So the outermost holder in a process takes a thread lock AND an advisory file lock on
    ``train/.board.lock`` (:func:`observatory.platform.make_file_lock` — ``flock`` on POSIX);
    nested holds (``set_lanes`` → card writes, a route's check → ``move_card``) only count depth.
    Where the platform has no file lock (or the lock file cannot be opened) it degrades to the
    thread lock alone — never to no lock, and never to a failed write."""

    def __init__(self) -> None:
        self._rlock = threading.RLock()
        self._depth = 0
        self._fh = None
        self._hold = None

    def __enter__(self):
        self._rlock.acquire()
        try:
            if self._depth == 0:
                self._take_file_lock()
            self._depth += 1
        except BaseException:
            self._rlock.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            self._depth -= 1
            if self._depth == 0:
                self._drop_file_lock()
        finally:
            self._rlock.release()
        return False

    def _take_file_lock(self) -> None:
        try:
            from observatory.platform import make_file_lock
            p = _train_dir() / ".board.lock"
            p.parent.mkdir(parents=True, exist_ok=True)
            fh = open(p, "a+", encoding="utf-8")
        except Exception:  # noqa: BLE001 — degrade to the thread lock, never fail the write
            return
        try:
            hold = make_file_lock().hold(fh)
            hold.__enter__()
        except Exception:  # noqa: BLE001
            fh.close()
            return
        self._fh, self._hold = fh, hold

    def _drop_file_lock(self) -> None:
        fh, hold = self._fh, self._hold
        self._fh = self._hold = None
        try:
            if hold is not None:
                hold.__exit__(None, None, None)
        finally:
            if fh is not None:
                fh.close()


_STORE_LOCK = _BoardLock()


def store_lock():
    """The store's mutation lock, for a caller that must CHECK something and then write as one
    step (the HTTP move/delete routes refuse a card a lane is departing; the autofeed and
    ``--live`` re-read the card they picked while taking its lane lock). Re-entrant, and held
    across processes (see :class:`_BoardLock`)."""
    return _STORE_LOCK


def _locked(fn):
    """Run a store mutation under :data:`_STORE_LOCK` (see there)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _STORE_LOCK:
            return fn(*args, **kwargs)
    return wrapper

# --------------------------------------------------------------------------- shape
#: The SIX board columns, in conveyor order (matches CREW_TRAIN_PLAN.md ASCII —
#: T1.5 inserts ⚙ LOADOUT, the fitting yard, between DESIGNING and ON RAILS).
VALID_STATUSES = ("designing", "loadout", "on_rails", "in_progress", "blocked", "shipped")

#: Every CLI agent the train can pick per role (CREW_TRAIN_PLAN.md "Card anatomy").
VALID_AGENTS = (
    "claude", "codex", "opencode", "antigravity", "hermes", "grok", "kimi", "qwen",
)

#: The train has exactly ONE crew shape by design: supervisor + coder + auditor.
ROLE_KEYS = ("SU", "CO", "AU")

#: OPTIONAL seats a loadout MAY name on top of the fixed three — never a fourth fixed role
#: (the role defaults, Settings, the departure and the dry run all keep exactly three).
#: ``CO2`` is the SECOND CODER the auditor can switch the run to when the first coder cannot
#: finish (``bin/auditor switch-coder``). Absent / ``null`` / ``{}`` all mean unset; when set it
#: needs a real agent, and its model/effort are clamped exactly like CO's. No role default.
OPTIONAL_ROLE_KEYS = ("CO2",)

#: The recipe that shipped the whole post-§G queue (agent per role — plan default).
DEFAULT_ROLES = {"SU": "claude", "CO": "claude", "AU": "codex"}

#: The universal MODEL/REASONING sentinel: ``auto`` means OMIT that setup line — the
#: CLI keeps its own default (the stale-list guard, added 2026-07-05). Supersedes the
#: plan's earlier "default" wording for the two selectors.
AUTO = "auto"

#: Per-role LOADOUT defaults (agent + model + effort) when a card has none — the
#: recipe split (SU claude:opus:high · CO claude:sonnet · AU codex default/default).
#: The live values come from ``agent_config.json``'s ``role_defaults``; this is the
#: hardcoded fallback used when that file is missing/corrupt.
ROLE_DEFAULTS = {
    "SU": {"agent": "claude", "model": "opus",   "effort": "high"},
    "CO": {"agent": "claude", "model": "sonnet", "effort": AUTO},
    "AU": {"agent": "codex",  "model": AUTO,     "effort": AUTO},
}

#: A card always begins life in the DESIGNING column (the only paste-box column).
INITIAL_STATUS = "designing"

#: 🎫 TRACK ID (T1.7) — dependency lanes. A card's ``track`` is ``null`` (independent)
#: or an int ``1..8`` (8 fixed tracks/colours — finalized mid-flight 2026-07-05, up from 5).
#: Cards sharing a track form one chain; the T2 engine will SKIP a track that has a
#: BLOCKED/IN-PROGRESS card — that skip rule is T2's, NOT built here (this store only
#: carries + validates the id).
TRACK_MIN, TRACK_MAX = 1, 8

#: A card's own number of times back before its backup coder (CO2) takes over: ``null`` follows
#: Settings (``crew_train.coder_switch_after``), or an int ``1..5``, the range Settings uses too.
SWITCH_AFTER_MIN, SWITCH_AFTER_MAX = 1, 5

# Guardrails on user-pasted content. A spec paste box is generous but bounded so a
# runaway paste can never fill the disk; the title is a one-liner.
MAX_SPEC_BYTES = 256 * 1024   # 256 KiB of spec text
MAX_TITLE_LEN = 200
MAX_TEXT_LEN = 8000           # verdict / crew_id / merge_hash free-text slots
#: 🏷 SHORT NAME — the optional label a card wears in the /train rail yard's narrow lane cards
#: ("07b · Archive readers"). Counted in CHARACTERS (the " · " separator is multi-byte).
#: Empty = the page shows the full title.
MAX_SHORT_TITLE_LEN = 28

#: 🛤 How many parallel LANES the conveyor engine can run. The /train page reads this to decide
#: which lane lamps set the board's lane count; a lamp above it only previews its layout in the
#: browser (nothing saved). The engine runs one train PER LANE (one lock, status file and
#: calibration slot per lane — :mod:`conveyor_engine.runlock`), up to three.
LANES_SUPPORTED = 3
#: The lane count a board has when ``board.json`` says nothing — today's one-train board.
DEFAULT_LANES = 1
#: The statuses whose card pins its 🎫 colour to a lane: a waiting card of the same colour is
#: placed on THAT lane (same colour, same lane — a chain never splits across lanes).
_LANE_PINNING = ("on_rails", "in_progress", "blocked")

#: A safe slug: lowercase alnum, hyphen-separated, no leading hyphen — the SAME
#: shape ``stamps._SLUG_RE`` enforces, so a slug can never carry ``/``, ``..`` or
#: an absolute path into a card-file write.
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class TrainStoreError(Exception):
    """Base class for board-surface refusals (routes map these to HTTP codes)."""


class InvalidSlug(TrainStoreError):
    """A slug that is unsafe or malformed (fails :func:`valid_slug`)."""


class NotFound(TrainStoreError):
    """No card exists for the given slug."""


class InvalidField(TrainStoreError):
    """A payload field is missing, the wrong type, an unknown enum, or too large."""


# --------------------------------------------------------------------------- paths
def _train_dir() -> Path:
    """Root of the train store (``train/`` beside this file, env-overridable)."""
    env = os.environ.get("OBSERVATORY_TRAIN_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent / "train"


def _cards_dir() -> Path:
    return _train_dir() / "cards"


def _board_file() -> Path:
    return _train_dir() / "board.json"


def _agent_config_file() -> Path:
    return _train_dir() / "agent_config.json"


def _card_file(slug: str) -> Path:
    _require_slug(slug)
    return _cards_dir() / f"{slug}.json"


# --------------------------------------------------------------------------- slugs
def valid_slug(slug) -> bool:
    """True if ``slug`` is a safe, traversal-free card slug."""
    return isinstance(slug, str) and bool(_SLUG_RE.match(slug))


def _require_slug(slug: str) -> str:
    if not valid_slug(slug):
        raise InvalidSlug(f"unsafe or malformed slug: {slug!r}")
    return slug


def slugify(title: str) -> str:
    """Derive a safe slug from a free-text title (``_SLUG_RE`` shape).

    Lowercases, turns any run of non-alnum into a single hyphen, and trims stray
    hyphens. Falls back to ``"card"`` when nothing survives (e.g. an emoji-only
    title) so the result always matches :data:`_SLUG_RE`.
    """
    base = re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")
    return base or "card"


def _unique_slug(base: str) -> str:
    """``base`` if free, else ``base-2``, ``base-3`` … (never collides on disk)."""
    d = _cards_dir()
    slug = base
    n = 2
    while (d / f"{slug}.json").exists():
        slug = f"{base}-{n}"
        n += 1
    return slug


# ----------------------------------------------------------------------- utilities
def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write ``data`` as pretty JSON to ``path`` atomically (temp + os.replace).

    The temp file is a sibling in the SAME directory so the rename stays on one
    filesystem and is atomic; it is removed on any failure so no ``.part`` litter
    survives. Mirrors ``research_store.save``'s publish discipline.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + path.name + ".", suffix=".part", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _atomic.replace(tmp, path)  # atomic overwrite
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _role_defaults(cfg: dict | None = None) -> dict:
    """The per-role LOADOUT defaults ({SU,CO,AU: {agent,model,effort}}).

    Prefers ``agent_config.json``'s ``role_defaults`` block, falling back per field
    to :data:`ROLE_DEFAULTS` so a missing/partial config never leaves a role blank.
    """
    cfg = cfg if isinstance(cfg, dict) else read_agent_config()
    raw = cfg.get("role_defaults") if isinstance(cfg.get("role_defaults"), dict) else {}
    out = {}
    for k in ROLE_KEYS:
        base = dict(ROLE_DEFAULTS[k])
        rr = raw.get(k)
        if isinstance(rr, dict):
            a = rr.get("agent")
            if a in VALID_AGENTS:
                base["agent"] = a
            for fld in ("model", "effort"):
                if isinstance(rr.get(fld), str) and rr[fld]:
                    base[fld] = rr[fld]
        out[k] = base
    return out


def _agent_options(cfg: dict, agent: str, key: str) -> list:
    """The real option list (``models`` or ``efforts``) an agent exposes, from cfg.

    Empty list = no real switch surface (the UI still offers exactly ``auto``).
    """
    agents = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
    aCfg = agents.get(agent) if isinstance(agents.get(agent), dict) else {}
    opts = aCfg.get(key)
    return [str(x) for x in opts] if isinstance(opts, list) else []


def _agent_efforts_for_model(cfg: dict, agent: str, model: str) -> list:
    """The efforts an agent offers FOR A SPECIFIC model, per-model map first.

    Codex's efforts now differ per model (ultra exists only on sol/terra), so an agent
    MAY carry an ``efforts_by_model: {"<slug>": [...]}`` map beside the flat ``efforts``
    union. When ``model`` is a real slug with a map entry, that entry is the valid set;
    otherwise (no map, model ``auto``/unknown) it falls back to the flat ``efforts`` list
    — the exact behaviour agents without a map keep. Never raises; returns a list.
    """
    agents = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
    aCfg = agents.get(agent) if isinstance(agents.get(agent), dict) else {}
    ebm = aCfg.get("efforts_by_model")
    if isinstance(ebm, dict) and model and model != AUTO:
        per = ebm.get(model)
        if isinstance(per, list):
            return [str(x) for x in per]
    return _agent_options(cfg, agent, "efforts")


def _clamp_role(cfg: dict, base: dict) -> dict:
    """Clamp ``base``'s model/effort to what its agent really offers (stale → :data:`AUTO`)."""
    agent = base["agent"]
    if base["model"] != AUTO and base["model"] not in _agent_options(cfg, agent, "models"):
        base["model"] = AUTO
    # Effort is validated against THIS model's efforts (per-model map when present,
    # flat union otherwise) — a valid-on-another-model effort like ultra on gpt-5.5
    # clamps to auto rather than sealing an invalid /effort line.
    if base["effort"] != AUTO and base["effort"] not in _agent_efforts_for_model(
            cfg, agent, base["model"]):
        base["effort"] = AUTO
    return {"agent": base["agent"], "model": base["model"], "effort": base["effort"]}


def _apply_role_fields(k: str, base: dict, provided: dict) -> None:
    """Overlay ``provided``'s agent/model/effort onto ``base`` (validated, ``None`` → auto)."""
    if "agent" in provided:
        a = provided["agent"]
        if a not in VALID_AGENTS:
            raise InvalidField(f"unknown agent for {k}: {a!r}")
        base["agent"] = a
    for fld in ("model", "effort"):
        if fld in provided:
            v = provided[fld]
            if v is None:
                v = AUTO
            if not isinstance(v, str):
                raise InvalidField(f"loadout.{k}.{fld} must be a string")
            base[fld] = v


def _clean_optional_role(k: str, provided, cfg: dict):
    """An OPTIONAL seat (:data:`OPTIONAL_ROLE_KEYS`): ``None`` when unset (absent / ``null`` /
    ``{}``), else a clamped ``{agent, model, effort}``. Unlike the fixed three it has no role
    default to fall back on, so a set seat must name a real agent."""
    if provided is None or provided == {}:
        return None
    if not isinstance(provided, dict):
        raise InvalidField(f"loadout.{k} must be an object, or null to clear it")
    if provided.get("agent") not in VALID_AGENTS:
        raise InvalidField(f"loadout.{k} needs a real agent (got {provided.get('agent')!r}) — "
                           f"or null to clear it")
    base = {"agent": "", "model": AUTO, "effort": AUTO}
    _apply_role_fields(k, base, provided)
    return _clamp_role(cfg, base)


def _clean_loadout(loadout, *, cfg: dict | None = None) -> dict:
    """Return a full, validated LOADOUT: {SU,CO,AU: {agent,model,effort}} (+ ``CO2`` when set).

    Missing roles/fields fall back to :func:`_role_defaults`. The ``agent`` must be a
    known agent (:class:`InvalidField` otherwise — defence in depth on top of the UI's
    fixed selectors). ``model``/``effort`` are validated against the CHOSEN agent's
    real option list from ``agent_config.json``, but are STALE-TOLERANT: an unknown /
    no-longer-offered value is coerced to :data:`AUTO` (omit the line) rather than
    rejected — the same guard the ``auto`` sentinel gives the human.

    The OPTIONAL seats (:data:`OPTIONAL_ROLE_KEYS`) appear in the result ONLY when set, so a
    loadout without a second coder is exactly today's three keys.
    """
    cfg = cfg if isinstance(cfg, dict) else read_agent_config()
    defs = _role_defaults(cfg)
    if loadout is not None and not isinstance(loadout, dict):
        raise InvalidField("loadout must be an object of {SU,CO,AU: {agent,model,effort}}")
    if isinstance(loadout, dict):
        for k in loadout:
            if k not in ROLE_KEYS and k not in OPTIONAL_ROLE_KEYS:
                raise InvalidField(f"unknown role key: {k!r}")

    out = {}
    for k in ROLE_KEYS:
        base = dict(defs[k])
        provided = loadout.get(k) if isinstance(loadout, dict) else None
        if provided is not None:
            if not isinstance(provided, dict):
                raise InvalidField(f"loadout.{k} must be an object")
            _apply_role_fields(k, base, provided)
        # Clamp model/effort to what the (possibly just-changed) agent really offers.
        out[k] = _clamp_role(cfg, base)
    for k in OPTIONAL_ROLE_KEYS:
        entry = _clean_optional_role(k, loadout.get(k) if isinstance(loadout, dict) else None, cfg)
        if entry is not None:
            out[k] = entry
    return out


def loadout_warnings(loadout) -> list:
    """Advisory warnings for a loadout — said at seal time, never a refusal.

    Today one: the second coder (CO2) runs the SAME agent:model as the auditor, so the auditor
    would check its own model's work."""
    lo = loadout if isinstance(loadout, dict) else {}
    co2, au = lo.get("CO2"), lo.get("AU")
    if not (isinstance(co2, dict) and isinstance(au, dict)):
        return []
    if co2.get("agent") == au.get("agent") and co2.get("model") == au.get("model"):
        return [f"CO2 and AU are the same agent:model ({co2.get('agent')}:{co2.get('model')}) — "
                f"the auditor would check its own model's work"]
    return []


def _default_loadout(cfg: dict | None = None) -> dict:
    """A fresh, validated LOADOUT built purely from the role defaults."""
    return _clean_loadout(None, cfg=cfg)


def _clip_text(value, *, field: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidField(f"{field} must be a string")
    if len(value.encode("utf-8")) > limit:
        raise InvalidField(f"{field} too large ({limit} byte cap)")
    return value


# ------------------------------------------------------------------- 🎫 track id
def _clean_track(value):
    """Validate a ``track`` field into ``None`` or an int ``TRACK_MIN..TRACK_MAX``.

    Anything else — ``0``/``6`` (out of range), ``"red"`` (string), ``1.5`` (float),
    ``True``/``False`` (bool, which is an int subclass and must NOT sneak in as track
    1) — is an :class:`InvalidField`. ``None`` means an independent (untracked) card.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise InvalidField(f"track must be null or an integer {TRACK_MIN}..{TRACK_MAX}")
    if isinstance(value, int) and TRACK_MIN <= value <= TRACK_MAX:
        return value
    raise InvalidField(
        f"track must be null or an integer {TRACK_MIN}..{TRACK_MAX}, got {value!r}")


def _clean_switch_after(value):
    """Validate ``coder_switch_after`` into ``None`` (follow Settings) or an int
    ``SWITCH_AFTER_MIN..SWITCH_AFTER_MAX``; anything else, bools included, is an
    :class:`InvalidField`."""
    if value is None:
        return None
    if (isinstance(value, int) and not isinstance(value, bool)
            and SWITCH_AFTER_MIN <= value <= SWITCH_AFTER_MAX):
        return value
    raise InvalidField(f"coder_switch_after must be null or an integer "
                       f"{SWITCH_AFTER_MIN}..{SWITCH_AFTER_MAX}, got {value!r}")


# ------------------------------------------------------------------ 🛤 lanes
def _clean_lane(value):
    """Validate a ``lane`` into ``None`` or an int ``1..LANES_SUPPORTED`` (bool refused)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= LANES_SUPPORTED:
        raise InvalidField(f"lane must be null or an integer 1..{LANES_SUPPORTED}, got {value!r}")
    return value


def card_lane(card: dict, lanes: int | None = None) -> int:
    """The lane a card rides on a board of ``lanes`` lanes (read from the board when omitted).

    ``lane`` null — every card before lanes, and every card on a 1-lane board — is lane 1; so
    is a lane above the board's count (the lanes were lowered under it)."""
    n = lanes if isinstance(lanes, int) and lanes >= 1 else board_lanes()
    lane = card.get("lane") if isinstance(card, dict) else None
    if isinstance(lane, bool) or not isinstance(lane, int):
        return 1
    return lane if 1 <= lane <= n else 1


def _colour_lane(card: dict, cards: list, lanes: int):
    """``(lane, peer_slug)`` the card's 🎫 colour already rides, or ``(None, "")``.

    The peer is another card of the same track that is ON RAILS / IN PROGRESS / BLOCKED — a
    running or blocked one wins over a waiting one (it is the head of the chain)."""
    track = card.get("track")
    if track is None:
        return None, ""
    peers = [c for c in cards if c["slug"] != card["slug"] and c.get("track") == track
             and c.get("status") in _LANE_PINNING]
    if not peers:
        return None, ""
    rank = {"in_progress": 0, "blocked": 1, "on_rails": 2}
    peers.sort(key=lambda c: (rank.get(c["status"], 9), c["order"], c["created_at"]))
    return card_lane(peers[0], lanes), peers[0]["slug"]


def _least_loaded_lane(cards: list, lanes: int, *, exclude: str) -> int:
    """The lane with the fewest waiting + running cards (lowest lane on a tie)."""
    load = {n: 0 for n in range(1, lanes + 1)}
    for c in cards:
        if c["slug"] != exclude and c.get("status") in ("on_rails", "in_progress"):
            load[card_lane(c, lanes)] += 1
    return min(load, key=lambda n: (load[n], n))


# ------------------------------------------------------------------ 📁 repo path
# TILDE-CANONICAL repo path — the card carries WHERE the crew works, sealed with the
# rest of the loadout. These MIRROR the Holy plans' normaliser
# (``Local_AI_Chat/spec_schema.contract_repo_path`` + ``launch_bridge.
# expand_repo_path``) so a stored card path NEVER carries the operator's ``/home/<user>``
# — the board, the CLI and the T2 engine all see the portable ``~/…`` form. Mirrored
# (not imported) so this store stays dependency-free and outside the read-only scan set.
def _contract_repo_path(raw: str, *, home: str | None = None) -> str:
    """Normalise a repo path to its canonical TILDE-CONTRACTED form.

    Accepts the shapes a human/CLI may give (item 11 of the Holy contract)::

        /home/<you>/x            (absolute UNDER home)  -> ~/x   (username hidden)
        ~/x                      (already tilde)         -> ~/x   (idempotent)
        agent_observatory_v1/x   (bare relative == home-relative) -> ~/agent_observatory_v1/x
        /srv/x                   (absolute OUTSIDE home) -> /srv/x (nothing personal to hide)

    PURE shape step: reads only the HOME anchor, never probes the path on disk (the
    exist/is-dir 'no-match-no-go' gate lives in :func:`_require_sealable`). Raises
    :class:`InvalidField` for input that can't be a target repo: ``~``/``~/`` alone
    (home itself is not a repo — give a subfolder) or a form that escapes UP out of
    home via ``..`` (``os.path.normpath`` also collapses ``/srv/../home/<you>/x``).
    """
    if not isinstance(raw, str):
        raise InvalidField(f"repo_path must be a string, got {type(raw).__name__}")
    s = raw.strip()
    if not s:
        raise InvalidField("repo_path is empty")
    home_norm = _rp.home_anchor(home)

    if _rp.is_absolute(s):                      # incl. a Windows drive path (common/repo_path.py)
        resolved = os.path.normpath(s)
        if _rp.same(resolved, home_norm):
            raise InvalidField(
                "repo_path is your home directory itself, not a repo — give a subfolder")
        if _rp.under(resolved, home_norm):
            return _rp.tilde(resolved, home_norm)
        return _rp.outside(resolved)  # outside home — nothing personal to hide

    is_tilde, rest = _rp.tilde_rest(s)
    if is_tilde:
        if _rp.is_bare_home(s):
            raise InvalidField(
                "repo_path '~' is your home directory, not a repo — give a subfolder")
        if rest is None:
            raise InvalidField(f"repo_path {raw!r}: unsupported '~user' form — use '~/…'")
    else:
        rest = s  # bare relative == home-relative

    resolved = os.path.normpath(os.path.join(home_norm, rest))
    if _rp.same(resolved, home_norm):
        raise InvalidField("repo_path resolves to your home directory itself, not a repo")
    if _rp.under(resolved, home_norm):
        return _rp.tilde(resolved, home_norm)
    raise InvalidField(f"repo_path {raw!r} escapes your home directory via '..' — refused")


def _resolve_repo_path(canonical: str, *, home: str | None = None) -> str:
    """Expand a canonical ``~/…`` path to a real ABSOLUTE path on THIS machine.

    The ONE place ``~`` is expanded (against ``Path.home()`` at call time), mirroring
    ``launch_bridge.expand_repo_path``. Used only by the seal gate's exist check —
    stored cards always keep the portable ``~/…`` form.
    """
    home_norm = os.path.normpath(home if home is not None else str(Path.home()))
    s = str(canonical).strip()
    if s in ("~", "~/"):
        return home_norm
    if s.startswith("~/"):
        return os.path.normpath(os.path.join(home_norm, s[2:]))
    if s.startswith("/"):
        return os.path.normpath(s)
    return os.path.normpath(os.path.join(home_norm, s))


def _relativize_spec_file(spec_file: str, repo_path: str) -> str:
    """Best-effort: an ABSOLUTE ``spec_file`` that falls inside ``repo_path``'s resolved
    folder is rewritten repo-relative (POSIX separators) — trainctl's contract
    (``add``/``spec --spec-file``) is a path RELATIVE to the card's repo (T6: what a
    later SHIP ``git mv``'s todo/->archive/), but ``--spec-file /abs/path/under/the/repo``
    is a common, honest way to give it and gets silently mis-stored (and later a false
    "not under a todo/ dir" no-op at ship) without this. Opportunistic, never a hard
    requirement: empty/already-relative/no-repo-known/outside-the-repo all pass through
    unchanged — a raw string is always a valid stored ``spec_file``.
    """
    if not spec_file or not repo_path:
        return spec_file
    p = Path(spec_file)
    if not p.is_absolute():
        return spec_file
    try:
        resolved_repo = Path(_resolve_repo_path(repo_path)).resolve()
        rel = p.resolve().relative_to(resolved_repo)
    except (OSError, ValueError):
        return spec_file
    return rel.as_posix()


def _clean_repo_path(value) -> str:
    """Validate + tilde-contract a ``repo_path`` field. Empty stays ``""`` (unset).

    The empty string is a VALID stored state (a card whose path isn't set yet — the
    migration default, and what blocks the seal). Any non-empty value is contracted to
    ``~/…`` via :func:`_contract_repo_path` (which raises on unusable shapes).
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidField("repo_path must be a string")
    s = value.strip()
    return _contract_repo_path(s) if s else ""


def _require_sealable(card: dict) -> None:
    """Seal-gate extension (T1.7): refuse to seal without a REAL repo directory.

    Sealing REFUSES while ``repo_path`` is empty OR the resolved folder does not exist
    / is not a directory on this machine — 'no match, no go'. Non-git folders are
    allowed (departure git-inits; that's T2's job, not ours). Legacy cards sealed
    before this field existed keep their seal on READ (this gate only fires on a fresh
    seal), so the empty path just blocks any future RE-seal until a path is set.
    """
    rp = (card.get("repo_path") or "").strip()
    if not rp:
        raise InvalidField(
            "📁 repo path required before sealing — set it first (no path, no departure)")
    resolved = _resolve_repo_path(rp)
    if not os.path.isdir(resolved):
        raise InvalidField(
            f"📁 repo path not found as a directory on this machine: {rp} — no match, no go")


def _normalize_card(raw: dict, slug: str) -> dict:
    """Coerce an on-disk (possibly partial/legacy) card into the full shape.

    Robust to hand-edited or older files: every field gets a sane default so the
    board always renders. The slug is authoritative from the filename, never the
    file body (defence against a mismatched/forged ``slug`` field).
    """
    raw = raw if isinstance(raw, dict) else {}
    status = raw.get("status")
    if status not in VALID_STATUSES:
        status = INITIAL_STATUS
    try:
        order = float(raw.get("order", 0))
    except (TypeError, ValueError):
        order = 0.0

    # Loadout MIGRATION (T1.5): a card written before ⚙ LOADOUT has no ``loadout``
    # block. Seed it from the legacy per-role agent map (``roles``, T1) so the human's
    # earlier agent picks survive; model/effort fall to the role defaults. Cards with a
    # ``loadout`` are re-validated (stale model/effort → auto). Always unsealed unless
    # the file says otherwise. ``roles`` is kept as a derived agent-only view.
    cfg = read_agent_config()
    seed = raw.get("loadout")
    if not isinstance(seed, dict):
        legacy = raw.get("roles")
        if isinstance(legacy, dict):
            seed = {k: {"agent": legacy[k]} for k in ROLE_KEYS
                    if legacy.get(k) in VALID_AGENTS}
        else:
            seed = None
    loadout = _clean_loadout(seed, cfg=cfg)
    # derived agent-only view — an optional seat (CO2) is listed only when it is set
    roles = {k: loadout[k]["agent"] for k in (*ROLE_KEYS, *OPTIONAL_ROLE_KEYS) if k in loadout}

    # 🎫 TRACK + 📁 REPO PATH migration (T1.7): a card written before these fields has
    # neither. Existing + new cards default to track ``None`` (independent) and an empty
    # repo_path (""). Both are robust to hand-edited/garbage on-disk values (bad track →
    # None; non-string repo_path → ""); a stored ``~/…`` is kept as-is (not re-contracted
    # on read, so a legacy odd value can never raise while the board renders).
    track = raw.get("track")
    if isinstance(track, bool) or not (isinstance(track, int) and TRACK_MIN <= track <= TRACK_MAX):
        track = None
    switch_after = raw.get("coder_switch_after")        # garbage on disk ⇒ follow Settings
    if (isinstance(switch_after, bool) or not isinstance(switch_after, int)
            or not SWITCH_AFTER_MIN <= switch_after <= SWITCH_AFTER_MAX):
        switch_after = None
    repo_path = raw.get("repo_path")
    repo_path = repo_path if isinstance(repo_path, str) else ""

    # 📄 SPEC FILE (todo/→archive/ self-filing, T6): the on-disk path (relative to the
    # card's repo) the goal doc was authored at, set via ``trainctl add/spec --spec-file``.
    # A card minted before this field, or one whose spec was given inline, has none — both
    # normalize to "" (no doc to archive on ship, never an error).
    spec_file = raw.get("spec_file")
    spec_file = spec_file if isinstance(spec_file, str) else ""

    # 🏷 SHORT NAME: optional; a card minted before this field (or a hand-edited odd value)
    # reads as "" so the page falls back to the full title. Tolerant on read (clipped, never
    # raises) — the strict check lives in update_card.
    short_title = raw.get("short_title")
    short_title = short_title.strip()[:MAX_SHORT_TITLE_LEN] if isinstance(short_title, str) else ""

    # 🛤 LANE: which lane of the rail yard the card rides (null = lane 1; every card minted
    # before lanes). Tolerant on read: anything but an int 1..3 reads as null.
    lane = raw.get("lane")
    if isinstance(lane, bool) or not (isinstance(lane, int) and 1 <= lane <= LANES_SUPPORTED):
        lane = None

    return {
        "slug": slug,
        "title": str(raw.get("title") or slug),
        "short_title": short_title,  # 🏷 optional lane-card label ("" = show the title)
        "spec": raw.get("spec") if isinstance(raw.get("spec"), str) else "",
        "spec_file": spec_file,     # 📄 relative path of the authored goal doc, if any
        "status": status,
        "loadout": loadout,
        "sealed": bool(raw.get("sealed", False)),
        "roles": roles,   # derived agent-only view (compSummary / back-compat)
        "track": track,             # 🎫 dependency lane: None | 1..8
        "coder_switch_after": switch_after,   # times back before CO2 takes over: None (= Settings) | 1..5
        "lane": lane,               # 🛤 rail-yard lane: None (= lane 1) | 1..3
        "repo_path": repo_path,     # 📁 tilde-canonical (~/…) — where the crew works
        "order": order,
        "created_at": str(raw.get("created_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
        # status-specific slots — inert placeholders in T1 (wired T3+).
        "crew_id": raw.get("crew_id") if isinstance(raw.get("crew_id"), str) else "",
        "verdict": raw.get("verdict") if isinstance(raw.get("verdict"), str) else "",
        "merge_hash": raw.get("merge_hash") if isinstance(raw.get("merge_hash"), str) else "",
    }


# ------------------------------------------------------------------------- reads
def read_card(slug: str) -> dict | None:
    """Return the normalized card for ``slug``, or ``None`` if it doesn't exist."""
    if not valid_slug(slug):
        return None
    p = _card_file(slug)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    return _normalize_card(raw, slug)


def list_cards() -> list:
    """Every card, sorted by (column order, position, created_at) for stable render.

    A missing cards dir yields ``[]`` (the page always renders on a fresh install).
    """
    d = _cards_dir()
    cards = []
    try:
        names = sorted(d.glob("*.json"))
    except OSError:
        return cards
    for p in names:
        slug = p.stem
        if not valid_slug(slug):
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        cards.append(_normalize_card(raw, slug))
    status_rank = {s: i for i, s in enumerate(VALID_STATUSES)}
    cards.sort(key=lambda c: (status_rank.get(c["status"], 99), c["order"], c["created_at"]))
    return cards


def _cards_in(status: str, *, exclude: str | None = None) -> list:
    """Cards currently in ``status``, ordered — used to compute drop positions."""
    return [c for c in list_cards() if c["status"] == status and c["slug"] != exclude]


def clip_verdict(text, limit: int = MAX_TEXT_LEN) -> str:
    """``text`` cut to fit the card's ``verdict`` slot (``limit``, default :data:`MAX_TEXT_LEN` bytes).

    For the ENGINE's verdict mirror: a gate / SU verdict comes verbatim from log.md and has no
    length bound, and :func:`update_card` REJECTS an oversized verdict — which used to raise out
    of the conveyor loop, leaving the card in progress and an SU PASS never shipped (TRAINENG-02).
    The full text stays in the run's log.md; the card only mirrors it. Cuts on a UTF-8 character
    boundary and marks the cut."""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    marker = " … [clipped — full text in the run log]"
    room = max(0, limit - len(marker.encode("utf-8")))
    return raw[:room].decode("utf-8", errors="ignore") + marker


# ------------------------------------------------------------------------- writes
@_locked
def create_card(*, title: str, spec: str = "", loadout=None, spec_file: str = "") -> dict:
    """Mint a new card in DESIGNING and persist it. Returns the stored card.

    The slug is derived from the title and de-duplicated on disk. New cards land
    at the END of the DESIGNING column (highest order + 1) with the default LOADOUT
    (role defaults) and ``sealed`` False — DESIGNING is words-only; the crew is fit
    in ⚙ LOADOUT. ``spec_file`` (optional, 📄) is the goal doc's on-disk path relative
    to the card's repo — recorded so a later SHIP can self-file it todo/ → archive/.

    Runs under the store lock: picking the free slug and writing it are one step, so two
    creates with the same title get two cards instead of one overwriting the other (TRAINENG-04).
    """
    title = _clip_text(title if title is not None else "", field="title", limit=MAX_TITLE_LEN)
    title = title.strip() or "Untitled spec"
    if len(title) > MAX_TITLE_LEN:
        raise InvalidField(f"title too long ({MAX_TITLE_LEN} char cap)")
    spec = _clip_text(spec, field="spec", limit=MAX_SPEC_BYTES)
    loadout = _clean_loadout(loadout)
    spec_file = _clip_text(spec_file if isinstance(spec_file, str) else "",
                            field="spec_file", limit=MAX_TEXT_LEN).strip()

    _cards_dir().mkdir(parents=True, exist_ok=True)
    slug = _unique_slug(slugify(title))
    existing = _cards_in(INITIAL_STATUS)
    order = (max((c["order"] for c in existing), default=-1.0)) + 1.0
    now = _now_iso()
    card = {
        "slug": slug,
        "title": title,
        "spec": spec,
        "spec_file": spec_file,   # 📄 unset by default — where the authored goal doc lives
        "status": INITIAL_STATUS,
        "loadout": loadout,
        "sealed": False,
        "track": None,       # 🎫 independent by default — set in ⚙ LOADOUT
        "coder_switch_after": None,   # follows Settings until the card sets its own — ⚙ LOADOUT
        "repo_path": "",     # 📁 unset by default — DESIGNING is words-only
        "order": order,
        "created_at": now,
        "updated_at": now,
        "crew_id": "",
        "verdict": "",
        "merge_hash": "",
    }
    _atomic_write_json(_card_file(slug), card)
    return read_card(slug)


@_locked
def update_card(slug: str, **fields) -> dict:
    """Patch editable fields of a card in place. Returns the updated card.

    Accepts ``title``, ``short_title``, ``spec``, ``spec_file``, ``loadout``, ``track``,
    ``coder_switch_after``, ``repo_path``, ``sealed``, ``verdict``, ``merge_hash``, ``crew_id``. Unknown keys are
    rejected. ``short_title`` is a cosmetic label, editable in any column: a call that changes
    ONLY it leaves ``updated_at`` alone, because the page reads that stamp as a running card's
    "time since the last engine touch".
    Status/position changes go through :func:`move_card`, not here.

    SEAL rule: editing any part of the fitting — ``loadout``, ``track``, ``coder_switch_after``
    or ``repo_path``
    — UNSEALS the card (what you saw is what departs; the T2 engine reads these live, so a
    change must be re-completed — the "pull back to change" path) UNLESS the same call
    also passes an explicit ``sealed`` (which then wins, e.g. the [✓ LOADOUT COMPLETE]
    button that seals in one shot). Setting ``sealed`` True runs the seal gate
    (:func:`_require_sealable`): it REFUSES while ``repo_path`` is empty or its folder
    does not exist as a directory on this machine.
    """
    _require_slug(slug)
    card = read_card(slug)
    if card is None:
        raise NotFound(f"no card: {slug}")

    allowed = {"title", "short_title", "spec", "spec_file", "loadout", "track", "repo_path",
               "coder_switch_after", "sealed", "verdict", "merge_hash", "crew_id", "lane"}
    unknown = set(fields) - allowed
    if unknown:
        raise InvalidField(f"cannot update field(s): {', '.join(sorted(unknown))}")

    # SEALED-ON-RAILS INVARIANT: a card on 🚉 ON RAILS is queued and ARMED — it departs the
    # moment auto-feed reaches it. So its fitting is FROZEN here: nothing unseals in place.
    #
    # THE BUG THIS EXISTS FOR (live, 2026-07-20): the seal gate below in `move_card` is a
    # MOVE-time check, but the unseal-on-fitting-change rule underneath had no status
    # awareness — so editing an on-rails card's track/loadout/repo_path stripped its seal
    # while it KEPT its rails position. The picker then loud-skipped it forever ("not
    # sealed") with the reason visible only in the engine log, and the board showed a card
    # sitting on the rails looking perfectly ready. Auto-feed appeared broken; it was
    # correctly refusing an unarmed card.
    #
    # The way to change a queued card is to PULL IT BACK: a move to DESIGNING / ⚙ LOADOUT
    # unseals it (`move_card`), which is the same "what you saw is what departs" contract
    # stated the other way round. 🚂 IN PROGRESS is frozen for the stronger reason that the
    # engine reads these fields LIVE mid-run. Neither freeze touches the engine's own
    # writes (verdict / merge_hash / crew_id), which is why they are not listed here.
    _FROZEN = {
        "on_rails": ("🚉 on rails is sealed and ready to depart — move the card back to "
                     "⚙ Loadout to change its fitting"),
        "in_progress": ("🚂 in progress — press ⏹ STOP to halt the run before changing "
                        "its fitting"),
    }
    freeze_msg = _FROZEN.get(card.get("status") or "")
    if freeze_msg:
        touched = sorted({"loadout", "track", "coder_switch_after", "repo_path"} & set(fields))
        unsealing = "sealed" in fields and not bool(fields["sealed"])
        if touched or unsealing:
            what = ", ".join(touched) if touched else "sealed"
            raise InvalidField(f"cannot change {what}: {freeze_msg}")

    if "title" in fields:
        t = _clip_text(fields["title"], field="title", limit=MAX_TITLE_LEN).strip()
        card["title"] = t or card["title"]
    if "short_title" in fields:
        st = fields["short_title"]
        if st is None:
            st = ""
        if not isinstance(st, str):
            raise InvalidField("short_title must be a string")
        st = st.strip()
        if len(st) > MAX_SHORT_TITLE_LEN:
            raise InvalidField(f"short name too long ({len(st)} characters; max {MAX_SHORT_TITLE_LEN})")
        card["short_title"] = st
    if "spec" in fields:
        card["spec"] = _clip_text(fields["spec"], field="spec", limit=MAX_SPEC_BYTES)
    if "spec_file" in fields:
        v = fields["spec_file"]
        card["spec_file"] = _clip_text(v if isinstance(v, str) else "",
                                        field="spec_file", limit=MAX_TEXT_LEN).strip()
    if "loadout" in fields:
        card["loadout"] = _clean_loadout(fields["loadout"])
        card["sealed"] = False           # a fitting change invalidates the seal
    if "track" in fields:
        card["track"] = _clean_track(fields["track"])
        card["sealed"] = False           # a lane change is a fitting change (pull back)
    if "coder_switch_after" in fields:
        card["coder_switch_after"] = _clean_switch_after(fields["coder_switch_after"])
        card["sealed"] = False           # part of the fitting too
    if "repo_path" in fields:
        card["repo_path"] = _clean_repo_path(fields["repo_path"])
        card["sealed"] = False           # changing WHERE it departs invalidates the seal
    # Opportunistic spec_file normalization (T6): re-run whenever EITHER field just
    # changed — `trainctl add --repo X --spec-file <abs path under X>` stores spec_file
    # BEFORE repo_path exists (two separate API calls; create_card never sees repo_path),
    # so an absolute spec_file only becomes relativizable once repo_path lands here.
    if ("spec_file" in fields or "repo_path" in fields) and card.get("spec_file"):
        card["spec_file"] = _relativize_spec_file(card["spec_file"], card.get("repo_path") or "")
    if "sealed" in fields:
        want = bool(fields["sealed"])
        if want:
            _require_sealable(card)      # 📁 no path / no folder -> refuse loudly
        card["sealed"] = want
    if "verdict" in fields:
        card["verdict"] = _clip_text(fields["verdict"], field="verdict", limit=MAX_TEXT_LEN)
    if "merge_hash" in fields:
        card["merge_hash"] = _clip_text(fields["merge_hash"], field="merge_hash", limit=MAX_TEXT_LEN)
    if "crew_id" in fields:
        card["crew_id"] = _clip_text(fields["crew_id"], field="crew_id", limit=MAX_TEXT_LEN)
    if "lane" in fields:                 # the ENGINE's stamp at departure (the HTTP route never
        card["lane"] = _clean_lane(fields["lane"])   # forwards it — lanes move via move_card)

    if set(fields) != {"short_title"}:   # a label-only edit is not an engine touch
        card["updated_at"] = _now_iso()
    _atomic_write_json(_card_file(slug), card)
    return read_card(slug)


@_locked
def move_card(slug: str, *, status: str, order=None, by: str = "human", lane=None) -> dict:
    """Move a card to ``status`` at position ``order`` (an index within the column).

    Renumbers the destination column densely (0..n) so drag order persists exactly;
    also renumbers the source column when the card leaves it. ``order=None`` appends
    the card to the end of the destination column. Returns the moved card.

    ``by`` is the caller identity — the T4-STOP 🚂 IN PROGRESS lock. 🚂 IN PROGRESS is
    ENGINE-OWNED: only the conveyor engine (``by="engine"`` — its ``transitions`` movers)
    may move a card INTO or OUT of ``in_progress``. A human drag / trainctl / the HTTP
    move route all call with the default ``by="human"`` and are REFUSED both ways, so the
    live-drag bug that wedged a run (a human yanked an in-flight card back to LOADOUT, the
    engine hit a wrong-from-state error, its loop thread died without releasing the run
    lock) can no longer happen — the human presses ⏹ STOP, which halts the run and routes
    the card to ⛔ BLOCKED (human-movable) instead. Only IN PROGRESS is locked; ⛔ BLOCKED
    stays human-movable-out (the resolve-a-blocker workflow) and ✅ SHIPPED is unchanged.

    🛤 LANES — a move to ON RAILS lands on a lane, and ``order`` is the position WITHIN that
    lane. The lane is, in this order: the lane the card's 🎫 colour already rides (another card
    of the same track ON RAILS / IN PROGRESS / BLOCKED — a chain never splits across lanes; a
    different requested lane is overridden and the returned card's ``lane_note`` says so); else
    the requested ``lane``; else, for a card already on the rails, the lane it is on; else the
    least-loaded lane. With the board at one lane every card rides lane 1 and the column order
    is exactly today's. A card pulled back to DESIGNING / ⚙ LOADOUT drops its lane.
    """
    _require_slug(slug)
    if status not in VALID_STATUSES:
        raise InvalidField(f"unknown status: {status!r}")
    card = read_card(slug)
    if card is None:
        raise NotFound(f"no card: {slug}")
    if lane is not None:
        lane = _clean_lane(lane)

    # T4-STOP LOCK: 🚂 IN PROGRESS is engine-owned. A human can neither move a card OUT of
    # in_progress (its current status) nor INTO it (the target) — only the engine does.
    if by != "engine" and (card.get("status") == "in_progress" or status == "in_progress"):
        raise InvalidField(
            "🚂 IN PROGRESS is engine-owned — press ⏹ STOP to halt the run before moving this card")

    # SEAL gate (T1.5): only a card whose loadout is SEALED (what you saw is what
    # departs) may enter ON RAILS. Dropping into an editable pre-departure column
    # (DESIGNING / ⚙ LOADOUT) UNSEALS it — that is the "pull back to edit" path.
    if status == "on_rails" and not card.get("sealed"):
        raise InvalidField("loadout not sealed — click ✓ LOADOUT COMPLETE first")
    if status in ("designing", "loadout"):
        card["sealed"] = False
        card["lane"] = None

    src_status = card["status"]
    note = ""
    lane_of = None                          # the destination lane (ON RAILS only)
    if status == "on_rails":
        lanes = board_lanes()
        everything = list_cards()
        forced, peer = _colour_lane(card, everything, lanes)
        if lane is not None and lane > lanes:
            raise InvalidField(f"lane {lane} does not exist — the board has {lanes} lane(s)")
        if forced is not None:
            if lane is not None and lane != forced:
                note = (f"🎫 T{card['track']} rides lane {forced} (with {peer}) — same colour, "
                        f"same lane: placed on lane {forced}, not lane {lane}")
            lane_of = forced
        elif lane is not None:
            lane_of = lane
        elif src_status == "on_rails":
            lane_of = card_lane(card, lanes)
        else:
            lane_of = _least_loaded_lane(everything, lanes, exclude=slug)
        card["lane"] = lane_of

    dest = _cards_in(status, exclude=slug)   # ordered, without the moved card

    if lane_of is not None:
        # position WITHIN the lane: insert before that lane's idx-th card (or after its last)
        in_lane = [c for c in dest if card_lane(c, lanes) == lane_of]
        if order is None:
            idx = len(in_lane)
        else:
            try:
                idx = int(order)
            except (TypeError, ValueError, OverflowError):   # OverflowError: Infinity / 1e999
                raise InvalidField("order must be an integer index")
            idx = max(0, min(idx, len(in_lane)))
        if idx < len(in_lane):
            at = dest.index(in_lane[idx])
        elif in_lane:
            at = dest.index(in_lane[-1]) + 1
        else:
            at = len(dest)
        idx = at
    elif order is None:
        idx = len(dest)
    else:
        try:
            idx = int(order)
        except (TypeError, ValueError, OverflowError):   # OverflowError: Infinity / 1e999
            raise InvalidField("order must be an integer index")
        idx = max(0, min(idx, len(dest)))

    # Reindex the destination column with the moved card inserted at idx.
    ordered = dest[:idx] + [card] + dest[idx:]
    now = _now_iso()
    card["status"] = status
    for pos, c in enumerate(ordered):
        changed = (c["order"] != float(pos)) or (c["slug"] == slug)
        c["order"] = float(pos)
        if changed:
            if c["slug"] == slug:
                c["updated_at"] = now
            _atomic_write_json(_card_file(c["slug"]), c)

    # If the card left a different column, close the gap it left behind.
    if src_status != status:
        for pos, c in enumerate(_cards_in(src_status)):
            if c["order"] != float(pos):
                c["order"] = float(pos)
                _atomic_write_json(_card_file(c["slug"]), c)

    out = read_card(slug)
    if note:
        out["lane_note"] = note            # transient: never stored, the caller reports it
    return out


@_locked
def delete_card(slug: str) -> bool:
    """Remove a card's JSON file. Returns True if a file was removed."""
    _require_slug(slug)
    p = _card_file(slug)
    if not p.is_file():
        return False
    os.remove(p)
    return True


# --------------------------------------------------------------------- board flags
def _read_board_raw() -> dict:
    p = _board_file()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def _clean_board_lanes(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 3:
        return DEFAULT_LANES
    return value


def read_board() -> dict:
    """Board-level flags: ``maiden_departure_played`` (default False) and 🛤 ``lanes`` (1..3,
    default 1 — today's one-train board).

    The maiden-departure video plays in the banner ONCE EVER — the first time a
    crew departs (a card enters IN PROGRESS). T1 persists the flag and exposes the
    swap capability; the actual first-departure TRIGGER is wired in T3.
    """
    data = _read_board_raw()
    return {"maiden_departure_played": bool(data.get("maiden_departure_played", False)),
            "lanes": _clean_board_lanes(data.get("lanes"))}


def board_lanes() -> int:
    """How many lanes the board runs: ``board.json`` ``lanes``, capped at :data:`LANES_SUPPORTED`."""
    return min(read_board()["lanes"], LANES_SUPPORTED)


@_locked
def set_maiden_departure_played(played: bool = True) -> dict:
    """Persist the maiden-departure flag. (Capability for T3; inert in T1.)"""
    board = read_board()
    board["maiden_departure_played"] = bool(played)
    _atomic_write_json(_board_file(), board)
    return board


@_locked
def set_lanes(lanes, *, busy=None, claimed=None) -> dict:
    """Set the board's lane count (1..:data:`LANES_SUPPORTED`). Returns
    ``{"lanes", "previous", "moved": [{slug, lane}], "note"}``.

    * **raise** — WAITING (ON RAILS) cards of other colours are auto-placed onto the EMPTY lanes,
      one colour per lane, in queue order: on every lane that holds more than one colour, the
      colour that is running / blocked there (or else its head card's colour) stays, and each
      other colour moves as a whole to the next empty lane. An untracked card is a colour of
      its own. When the empty lanes run out the rest stay where they are.
    * **lower** — REFUSED while a lane being removed has a departing or running train (an IN
      PROGRESS card on it, or a lane named in ``busy`` — ``{lane: "what is on it"}``, the
      engine's live run locks, which the caller passes in because this store never imports the
      engine). Otherwise every waiting / blocked card on a removed lane moves to lane 1, after
      lane 1's own cards, in its queue order.

    ``claimed`` — ``{slug: lane}`` — the cards a lane is DEPARTING right now (its run lock names
    them; they are still ON RAILS through their pre-flight). A claimed card counts as RUNNING on
    its lane: its colour is that lane's own and is never redistributed, so a chain can never be
    split under a departure. The caller reads the claims under :func:`store_lock` (the same lock
    a departure claims under), which this function also holds.
    """
    n = _clean_lane(lanes) if lanes is not None else None
    if n is None:
        raise InvalidField(f"lanes must be an integer 1..{LANES_SUPPORTED}")
    if claimed is None or busy is None:
        live = _live_lane_locks()            # a direct call: read the departures' claims here
        if busy is None:
            busy = {lane: f"run {lk.get('run_id')}" for lane, lk in live.items()}
        if claimed is None:
            claimed = {str(lk.get("card_slug")): lane for lane, lk in live.items()
                       if lk.get("card_slug")}
    prev = board_lanes()
    cards = list_cards()
    moved: list = []
    note = ""
    if n < prev:
        removed = range(n + 1, prev + 1)
        for L in removed:
            running = [c for c in cards if c["status"] == "in_progress" and card_lane(c, prev) == L]
            if running:
                c = running[0]
                raise InvalidField(
                    f"lane {L} has a running train ({c['slug']}, run {c.get('crew_id') or '?'}) "
                    f"— stop it or let it finish before lowering the lanes to {n}")
            what = (busy or {}).get(L) or (busy or {}).get(str(L))
            if what:
                raise InvalidField(
                    f"lane {L} has a departing train ({what}) — wait for it before lowering "
                    f"the lanes to {n}")
        rails = [c for c in cards if c["status"] == "on_rails"]
        keep = [c for c in rails if card_lane(c, prev) <= n]
        move = [c for c in rails if card_lane(c, prev) > n]
        for c in move:
            c["lane"] = 1
            moved.append({"slug": c["slug"], "lane": 1})
        # lane 1's own cards first, then the moved ones in their queue order
        lane1 = [c for c in keep if card_lane(c, prev) == 1]
        others = [c for c in keep if card_lane(c, prev) != 1]
        for pos, c in enumerate(lane1 + move + others):
            if c["order"] != float(pos) or c in move:
                c["order"] = float(pos)
                _atomic_write_json(_card_file(c["slug"]), c)
        for c in cards:
            if c["status"] == "blocked" and isinstance(c.get("lane"), int) and c["lane"] > n:
                c["lane"] = 1
                _atomic_write_json(_card_file(c["slug"]), c)
        if moved:
            note = f"{len(moved)} waiting card(s) moved from the removed lane(s) to lane 1"
    elif n > prev:
        moved = _auto_place(cards, prev, n, claimed or {})
        if moved:
            note = "; ".join(f"{m['slug']} → lane {m['lane']}" for m in moved)
    board = read_board()
    board["lanes"] = n
    _atomic_write_json(_board_file(), board)
    return {"lanes": n, "previous": prev, "moved": moved, "note": note}


def _live_lane_locks() -> dict:
    """``{lane: lock}`` of the conveyor's live run locks — read lazily (the engine is a sibling
    package; a store that cannot see it reads no claims). Only for :func:`set_lanes` callers that
    did not pass the claims in."""
    try:
        from conveyor_engine import runlock
        return runlock.live_locks()
    except Exception:  # noqa: BLE001
        return {}


def _auto_place(cards: list, prev: int, n: int, claimed=None) -> list:
    """Raise helper: spread waiting colours onto the empty lanes (see :func:`set_lanes`)."""
    claimed = claimed or {}

    def group_key(c):
        return ("t", c["track"]) if c.get("track") is not None else ("s", c["slug"])

    def runs_here(c) -> bool:                # running / blocked — or claimed by a departure
        return c["status"] in ("in_progress", "blocked") or c["slug"] in claimed

    rails = sorted((c for c in cards if c["status"] == "on_rails"),
                   key=lambda c: (c["order"], c["created_at"]))
    pinned_tracks = {c["track"] for c in cards if runs_here(c) and c.get("track") is not None}
    used = {card_lane(c, prev) for c in cards if c["status"] in _LANE_PINNING}
    empty = [L for L in range(1, n + 1) if L not in used]
    # per lane: its colour groups in queue order
    lanes_groups: dict = {}
    for c in rails:
        L = card_lane(c, prev)
        groups = lanes_groups.setdefault(L, {})
        groups.setdefault(group_key(c), []).append(c)
    # what stays on each lane: the colour(s) running / blocked there — whether or not they have a
    # waiting card of their own — else (an idle lane) the head card's colour
    movable: list = []
    for L, groups in lanes_groups.items():
        running_here = {group_key(c) for c in cards if runs_here(c) and card_lane(c, prev) == L}
        keys = list(groups)                  # insertion = queue order of each group's head
        anchors = running_here or {keys[0]}
        for k in keys:
            if k in anchors or (k[0] == "t" and k[1] in pinned_tracks):
                continue                     # the lane's own colour / a colour pinned by its runner
            movable.append(groups[k])
    movable.sort(key=lambda g: (g[0]["order"], g[0]["created_at"]))
    moved: list = []
    for group, L in zip(movable, empty):
        for c in group:
            c["lane"] = L
            _atomic_write_json(_card_file(c["slug"]), c)
            moved.append({"slug": c["slug"], "lane": L})
    return moved


# ------------------------------------------------------------------ role prompts
#: The three editable ROLE-INSTRUCTION bodies (lowercase role tokens, one per
#: briefing): the "your job / what to check" prose ``conveyor_engine/briefings.py``
#: renders INSIDE each briefing. The engine-owned PROTOCOL parts (join line, verdict
#: commands, ``PASS|NEEDS_FIX|FAIL`` discipline) are NEVER stored here — the engine
#: always appends those itself, so a bad edit can make an agent dumber, never make
#: the engine blind.
ROLE_PROMPT_KEYS = ("co", "au", "su")

#: Per-body size cap (characters). Oversize is REJECTED at save time, never truncated.
MAX_ROLE_PROMPT_CHARS = 8000


def _role_prompts_file() -> Path:
    return _train_dir() / "role_prompts.json"


def _role_prompts_defaults_file() -> Path:
    return _train_dir() / "role_prompts.defaults.json"


def read_role_prompts() -> dict:
    """The RAW saved instruction bodies: ``{"co": str, "au": str, "su": str}``.

    ``""`` for a missing file / missing key / non-string value — the caller
    (``conveyor_engine.briefings``) treats blank as "use the built-in default".
    Never raises: a corrupt file reads as all-blank so briefings always render.
    """
    p = _role_prompts_file()
    raw = {}
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = data
        except (OSError, json.JSONDecodeError):
            raw = {}
    return {k: raw[k] if isinstance(raw.get(k), str) else "" for k in ROLE_PROMPT_KEYS}


def read_role_prompt_defaults() -> dict:
    """The operator-seeded BACKUP bodies: ``{"co": str, "au": str, "su": str}``.

    Read-only, hand-maintained companion to :func:`read_role_prompts` at
    ``train/role_prompts.defaults.json`` — the source the "Load defaults" UI button
    fills the edit boxes from (the operator still presses "Save prompts" to apply).
    Nothing in this module ever writes this file. Same sanitizing as
    :func:`read_role_prompts`: ``""`` for a missing file / missing key / non-string
    value / oversized value; a corrupt file reads as all-blank, never raises.
    """
    p = _role_prompts_defaults_file()
    raw = {}
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = data
        except (OSError, json.JSONDecodeError):
            raw = {}
    return {
        k: raw[k] if isinstance(raw.get(k), str) and len(raw[k]) <= MAX_ROLE_PROMPT_CHARS else ""
        for k in ROLE_PROMPT_KEYS
    }


def write_role_prompts(partial) -> dict:
    """Merge a PARTIAL save (``{co?, au?, su?}``) into ``role_prompts.json`` atomically.

    Only the keys present are touched; each must be a string of at most
    :data:`MAX_ROLE_PROMPT_CHARS` characters (:class:`InvalidField` otherwise — reject,
    never truncate). Saving ``""``/whitespace stores blank, which reads back as "use
    the built-in default". Unknown keys are rejected. Returns the full raw saved state.
    """
    if not isinstance(partial, dict):
        raise InvalidField("body must be an object of {co?, au?, su?}")
    unknown = set(partial) - set(ROLE_PROMPT_KEYS)
    if unknown:
        raise InvalidField(f"unknown role prompt key(s): {', '.join(sorted(unknown))}")
    for k in ROLE_PROMPT_KEYS:
        if k in partial:
            v = partial[k]
            if not isinstance(v, str):
                raise InvalidField(f"role prompt '{k}' must be a string")
            if len(v) > MAX_ROLE_PROMPT_CHARS:
                raise InvalidField(
                    f"role prompt '{k}' too large ({len(v)} chars; "
                    f"{MAX_ROLE_PROMPT_CHARS} char cap)")
    state = read_role_prompts()
    for k in ROLE_PROMPT_KEYS:
        if k in partial:
            state[k] = partial[k]
    _atomic_write_json(_role_prompts_file(), state)
    return read_role_prompts()


# ------------------------------------------------------------------ agent config
def read_agent_config() -> dict:
    """The per-agent setup-command config that drives each card's launch sequence.

    Read-only in T1: the UI resolves the shown `SU · claude → /model opus → …`
    pipeline from this so the format is REAL (not faked in the template). Returns a
    safe empty-ish shape if the placeholder file is missing/corrupt.
    """
    p = _agent_config_file()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"agents": {}, "roles": {}}


def _validate_role_defaults_payload(payload, *, cfg: dict | None = None) -> dict:
    """Strict validator for an operator SAVE of role_defaults (Settings, T1.8+).

    Mirrors :func:`_clean_loadout`'s semantics but is INTENTIONALLY loud instead of
    stale-tolerant: a Settings save is an explicit human action, so an unknown/``auto``
    agent or a model/effort the chosen agent doesn't really offer is an
    :class:`InvalidField` (→ 400), never a silent clamp. ``cfg`` (from
    :func:`read_agent_config`) supplies the real agents/switch-surface to validate
    against; pass it in when the caller already has a fresh read.
    """
    cfg = cfg if isinstance(cfg, dict) else read_agent_config()
    if not isinstance(payload, dict):
        raise InvalidField("role_defaults must be an object of {SU,CO,AU: {agent,model,effort}}")
    unknown = set(payload) - set(ROLE_KEYS)
    if unknown:
        raise InvalidField(f"unknown role key(s): {', '.join(sorted(unknown))}")
    missing = set(ROLE_KEYS) - set(payload)
    if missing:
        raise InvalidField(f"missing role(s): {', '.join(sorted(missing))}")

    out = {}
    for k in ROLE_KEYS:
        entry = payload[k]
        if not isinstance(entry, dict):
            raise InvalidField(f"role_defaults.{k} must be an object")
        agent = entry.get("agent")
        if agent == AUTO or agent not in VALID_AGENTS:
            raise InvalidField(
                f"role_defaults.{k}.agent must be a real agent (got {agent!r}) — 'auto' is not allowed here")
        model = entry.get("model")
        for fld, optkey in (("model", "models"), ("effort", "efforts")):
            v = entry.get(fld)
            if not isinstance(v, str) or not v:
                raise InvalidField(f"role_defaults.{k}.{fld} is required")
            # Effort is checked against THIS model's efforts (per-model map when present),
            # so an effort valid on another model (ultra on gpt-5.5) is rejected loudly.
            allowed = (_agent_efforts_for_model(cfg, agent, model) if fld == "effort"
                       else _agent_options(cfg, agent, optkey))
            if v != AUTO and v not in allowed:
                raise InvalidField(
                    f"role_defaults.{k}.{fld} {v!r} is not offered by {agent!r} "
                    f"— use one of its real {optkey} or 'auto'")
        out[k] = {"agent": agent, "model": entry["model"], "effort": entry["effort"]}
    return out


def write_role_defaults(payload) -> dict:
    """Validate + atomically persist a NEW ``role_defaults`` block, operator SAVE path.

    Reads ``agent_config.json`` fresh, validates ``payload`` strictly (see
    :func:`_validate_role_defaults_payload`), then rewrites ONLY the ``role_defaults``
    key of the SAME on-disk dict — ``agents`` (the real per-agent switch surface) and
    ``_comment`` come back untouched, byte-for-byte the values that were already there.
    Returns the fresh :func:`describe_agent_config` shape (no caching survives a save).
    """
    cfg = read_agent_config()
    validated = _validate_role_defaults_payload(payload, cfg=cfg)
    cfg["role_defaults"] = validated
    _atomic_write_json(_agent_config_file(), cfg)
    return describe_agent_config()


def write_agent_favorites(agent: str, models) -> dict:
    """Persist ONE agent's FAVOURITE models (the board's model picker shortlist).

    Kept in ``agent_config.json`` beside the probed catalog, and deliberately NOT written by
    calibration: :func:`write_agent_calibration` only assigns the fields it was handed, so a
    recalibration replaces ``models`` and leaves this shortlist alone. Entries are validated
    syntactically (str, no ``auto`` sentinel, deduped) but NOT pruned against the catalog — a model
    that vanishes from one probe and returns in the next would otherwise silently lose its star.
    Returns the fresh :func:`describe_agent_config` shape.
    """
    if agent not in VALID_AGENTS:
        raise InvalidField(f"unknown agent for favorites: {agent!r}")
    if not isinstance(models, list):
        raise InvalidField("favorites must be a list of model ids")
    cfg = read_agent_config()
    agents = cfg.get("agents")
    if not isinstance(agents, dict):
        agents = {}
        cfg["agents"] = agents
    entry = agents.get(agent)
    if not isinstance(entry, dict):
        entry = {}
        agents[agent] = entry
    entry["favorites"] = _clean_option_list(models)
    _atomic_write_json(_agent_config_file(), cfg)
    return describe_agent_config()


def _clean_option_list(values) -> list:
    """A stored models/efforts list: str-coerced, blanks + the ``auto`` sentinel dropped, deduped.

    ``auto`` is a UI-PREPENDED sentinel (the omit-the-line default) — it is NEVER stored in a real
    switch-surface list. A parser that let it slip in is scrubbed here so the guard can't be defeated.
    """
    out: list = []
    for v in values or []:
        s = str(v).strip()
        if s and s != AUTO and s not in out:
            out.append(s)
    return out


def write_agent_calibration(agent: str, *, models=None, efforts=None, efforts_by_model=None,
                            observed=None, setup_template=None, calibrated_at=None) -> dict:
    """Persist ONE agent's freshly-probed switch surface into ``agent_config.json`` — the T2
    calibration WRITE path (conveyor_engine.calibration is the only caller).

    Reads the config fresh, mutates ONLY ``agents[<agent>]`` (creating it if new), and atomically
    rewrites the SAME on-disk dict — every OTHER agent's entry, ``role_defaults`` and ``_comment``
    come back byte-for-byte. A field left ``None`` is untouched (the stale-list guard: the caller
    passes ``None`` for anything a parse failure couldn't produce, so a good list is never clobbered
    by junk); a provided list/dict REPLACES that field, with ``auto`` scrubbed out of any list.
    ``calibrated_at`` (ISO) is stamped on the agent entry. Rejects an unknown agent loudly. Returns
    the fresh :func:`describe_agent_config` shape.
    """
    if agent not in VALID_AGENTS:
        raise InvalidField(f"unknown agent for calibration: {agent!r}")
    cfg = read_agent_config()
    agents = cfg.get("agents")
    if not isinstance(agents, dict):
        agents = {}
        cfg["agents"] = agents
    entry = agents.get(agent)
    if not isinstance(entry, dict):
        entry = {}
        agents[agent] = entry

    if models is not None:
        entry["models"] = _clean_option_list(models)
    if efforts is not None:
        entry["efforts"] = _clean_option_list(efforts)
    if efforts_by_model is not None:
        if not isinstance(efforts_by_model, dict):
            raise InvalidField("efforts_by_model must be an object of {slug: [efforts]}")
        entry["efforts_by_model"] = {
            str(slug): _clean_option_list(levels) for slug, levels in efforts_by_model.items()}
    if setup_template is not None:
        if not isinstance(setup_template, list):
            raise InvalidField("setup_template must be a list of command steps")
        entry["setup_template"] = [str(s) for s in setup_template]
    if observed is not None:
        if not isinstance(observed, dict):
            raise InvalidField("observed must be an object")
        entry["observed"] = observed
    entry["calibrated_at"] = str(calibrated_at) if calibrated_at else _now_iso()

    _atomic_write_json(_agent_config_file(), cfg)
    return describe_agent_config()


def describe_agent_config() -> dict:
    """Read-only summary for Settings § "Crew Train defaults" (display-only).

    Re-reads ``agent_config.json`` fresh (no caching survives an edit) and shapes
    exactly what the Settings page needs: the per-role LOADOUT defaults a fresh
    card starts with, and each agent's real models/efforts switch surface.
    """
    cfg = read_agent_config()
    agents_raw = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
    agents = {}
    for name in agents_raw:
        entry = agents_raw.get(name) if isinstance(agents_raw.get(name), dict) else {}
        agents[name] = {
            "models": _agent_options(cfg, name, "models"),
            "efforts": _agent_options(cfg, name, "efforts"),
            # T2 calibration surface: when this agent was last probed + any provider-level
            # evidence (hermes/kimi) — display-only, absent for a never-calibrated agent.
            "calibrated_at": entry.get("calibrated_at") if isinstance(entry.get("calibrated_at"), str) else "",
            "observed": entry.get("observed") if isinstance(entry.get("observed"), dict) else None,
            # FAVOURITES: the operator's shortlist of models for this agent. The board's model
            # picker shows these instead of the whole catalog (opencode alone probes 100+ ids, of
            # which a handful are usable) — display only; a card already carrying a non-favourite
            # model stays valid, because validation reads `models`, never this.
            "favorites": _agent_options(cfg, name, "favorites"),
        }
    return {
        "ok": True,
        "role_defaults": _role_defaults(cfg),
        "agents": agents,
        "auto": AUTO,
    }


# ------------------------------------------------------------------------ describe
def describe() -> dict:
    """The full board state for ``GET /api/train/state`` (cards + flags + config)."""
    cfg = read_agent_config()
    return {
        "ok": True,
        "cards": list_cards(),
        "board": read_board(),
        "agent_config": cfg,
        "statuses": list(VALID_STATUSES),
        "agents": list(VALID_AGENTS),
        "role_keys": list(ROLE_KEYS),
        "optional_role_keys": list(OPTIONAL_ROLE_KEYS),   # CO2 — shown only when a card sets it
        "default_roles": dict(DEFAULT_ROLES),
        "role_defaults": _role_defaults(cfg),   # loadout defaults (agent+model+effort)
        "auto": AUTO,                            # the omit-the-line sentinel
        "track_min": TRACK_MIN,                  # 🎫 dependency-lane range (1..8)
        "track_max": TRACK_MAX,
        "switch_after_min": SWITCH_AFTER_MIN,    # a card's own "switch after" range (1..5)
        "switch_after_max": SWITCH_AFTER_MAX,
        "short_title_max": MAX_SHORT_TITLE_LEN,  # 🏷 the page shows the short-name field when set
        "lanes_supported": LANES_SUPPORTED,      # 🛤 lane lamps above this only preview
    }

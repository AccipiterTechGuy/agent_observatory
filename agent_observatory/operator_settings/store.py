"""Small YAML settings store for operator-tunable observatory controls.

This package is intentionally a sibling of ``observatory/`` so app.py's read-only
self-check can stay scoped to passive observer code while settings writes remain isolated.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import tempfile
import threading
from pathlib import Path
from typing import Any

import yaml
from common import atomic as _atomic   # os.replace, retried while a reader holds the file (Windows)


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CREW_ALL_ABOARD_TIMEOUT_SECONDS = 24 * 60 * 60
# A role's TURN may take hours: a coder that builds, runs a suite, or drives a nested
# validation crew is working the whole time. The engine's turn limit is IDLE-based (it
# resets on any progress), but its liveness sensors only see the pane's own screen and
# process tree — work happening OUTSIDE that tree (e.g. a scratch crew whose panes hang
# off ptyd) reads as "no progress" and the turn is killed mid-flight. That is how train
# run 2026-07-14_0012 lost a coder at 5 minutes of waiting while its validation crew ran
# on to completion. Until liveness can see out-of-tree progress, the operator owns this
# cap, and it is generous by default — same 24h tolerance as the other crew caps.
DEFAULT_CREW_TURN_TIMEOUT_SECONDS = 24 * 60 * 60
DEFAULT_FINISHED_DISPLAY_SECONDS = 12
DEFAULT_LONG_IDLE_AFTER_SECONDS = 45 * 60
DEFAULT_THINKING_TIMEOUT_SECONDS = 45
MAX_CREW_TIMEOUT_SECONDS = 30 * 24 * 60 * 60

# Terminal-grid scaling. These defaults are byte-for-byte today's browser behaviour; merely
# shipping the settings surface must not change an operator's grid until they move a control.
PANE_GRID_DEFAULTS = {
    "max_live": 6,
    "scrollback": 3000,
    "detached_render": "snapshot",
    "attach_margin_px": 200,
    "repaint_ms": 500,
}
PANE_GRID_RANGES = {
    "max_live": (1, 24),
    "scrollback": (500, 20000),
    "attach_margin_px": (0, 2000),
    "repaint_ms": (100, 5000),
}
PANE_GRID_DETACHED_RENDERS = ("blank", "snapshot")

# Gallery settings constants
_TARGET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_PANE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

# Wavefront custom-command NAME (item 12): a slash-command-safe token — the soldier invokes it as
# ``/<name>``, so no spaces/metacharacters. The COMMAND line itself is free-form (run verbatim with the
# soldier's own privileges in its workspace) and is only bounded in length/count to keep the env var sane.
_WAVEFRONT_CMD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
_WAVEFRONT_CMD_MAX = 50          # at most this many custom commands
_WAVEFRONT_CMD_LINE_MAX = 2000   # chars per command line

log = logging.getLogger(__name__)

# Serializes the load → revision-check → write transaction in save_gallery_settings
# so that concurrent same-revision requests produce exactly one success and one
# GalleryRevisionConflict rather than a silent overwrite.
_SETTINGS_LOCK = threading.Lock()


def settings_path() -> Path:
    return Path(os.environ.get(
        "OBSERVATORY_OPERATOR_SETTINGS_PATH",
        str(ROOT / "config" / "operator_settings.yaml"),
    ))


# loop_engine (Cli_loop_Engine): the safety allowlist of words the UI dropdown offers. The engine may
# only ever type one of these; "continue" is always force-included so the default is never orphaned.
DEFAULT_LOOP_ENGINE_ALLOWED_WORDS = [
    "continue", "proceed", "resume", "keep going", "go ahead", "carry on",
]
# An allowed_word may contain ONLY letters/digits/underscore/space (1-32 chars): no shell
# metacharacters, redirects, or punctuation that could turn a nudge into a command.
_LOOP_WORD_RE = re.compile(r"^[\w ]{1,32}$")

# ── Agent spawn commands (Settings → Agent spawn commands) ────────────────────────────
# Operator-editable spawn-argv overrides for the 8 AI CLIs, one per LANE:
#   * "interactive" — the Live page's "+ Claude / + Codex / …" buttons (config.AGENT_ARGV);
#   * "autonomous"  — what BOTH crew engines AND the Crew Train spawn (config.CREW_RUNTIMES).
# Crew and crew train INTENTIONALLY share the one autonomous table, so one override changes
# both. Stored as the ``spawn_commands`` block:
#   spawn_commands: {interactive: {claude: "claude --flag"}, autonomous: {...}}
# ONLY overridden entries are present — an absent entry means the code default, and the
# AGENT_ARGV / CREW_RUNTIMES literals in config.py stay unchanged as those defaults.
SPAWN_COMMAND_KINDS = ("interactive", "autonomous")
# The operator-flag surface: the 8 AI CLIs. The shell entries (bash/python/top/vim) and the
# `local` wavefront runtime are deliberately EXCLUDED — they are not operator-flag surfaces
# (the wavefront soldier's knobs have their own section above).
SPAWN_COMMAND_AGENTS = ("claude", "codex", "opencode", "qwen",
                        "antigravity", "kimi", "hermes", "grok")

# Conversation transcript source (2026-08-07 operator decision; claude first, codex and kimi
# joined on 2026-08-14, qwen next on the same track, grok last on its own gated card, opencode
# joined on 2026-08-15 — the first SQLite-store lane; hermes the same day, the second;
# antigravity the same day, bound by its held presence lock).
# "screen" is today's behaviour everywhere; "provider" makes NEWLY SPAWNED
# claude/codex/kimi/qwen/grok/opencode/hermes/antigravity
# panes read
# their Conversation from the vendor session store bound at spawn. The value is read ONCE, at
# spawn time — a running pane keeps the source it started with, forever, in either direction.
# HologramChat speech settings (card 2026-10-30): ONE server-owned preference for the
# desktop app — Station, the floating heads, the HGC Gallery and web Settings all read and
# write these through /api/settings; nothing else is an authority. The browser HologramChat
# (and its holo.talk_mode / HOLO_TALK_MODE rollback switch) was retired on 2026-10-30: a
# stored talk_mode is ignored on load, dropped on the next save, and refused on write.
#   tts_engine  which engine SPEAKS replies (each head's own voice for that engine)
#   stt_engine  "" = the speech service's default (Parakeet), else the named engine
#   silence_ms  hands-free pause before a turn is sent — Station's own choice list
# The STT names mirror vtt_client._ENGINES and the pause list mirrors heads/station.py
# VAD_CHOICES (a test pins both, so the two surfaces can never offer different values).
HOLO_TTS_ENGINES = ("kokoro", "chatterbox")
HOLO_STT_ENGINES = ("", "parakeet", "nemotron")
HOLO_SILENCE_MS_CHOICES = (400, 600, 800, 1000, 1200, 1500, 2000, 3000, 4000, 5000, 6000)
HOLO_VOICE_DEFAULTS = {"tts_engine": "kokoro", "stt_engine": "", "silence_ms": 3000}
HOLO_VOICE_FIELDS = tuple(HOLO_VOICE_DEFAULTS)
# Who set a value: the shipped default, the operator (either Settings surface), or a one-time
# import from legacy storage (the desktop app's own config.json, or one browser's localStorage).
HOLO_PROVENANCE = ("default", "operator", "native", "browser")
HOLO_UPDATED_BY = ("settings", "station")
HOLO_BROWSER_IMPORTS_KEPT = 10

CHAT_TRANSCRIPT_SOURCES = ("screen", "provider")
DEFAULT_CHAT_TRANSCRIPT_SOURCE = "screen"

# Screenshots in chat: how long a SENT image is kept before the attachment store's sweep deletes
# it. The first screenshot card set a 14-day floor; 7 days is the one value below it and exists
# only because the operator chose it in the approved Settings mockup (2026-10-27). Unsent drafts
# are not configurable (24 h, attachment_store).
ATTACHMENT_RETENTION_DAYS = (7, 30, 90)
DEFAULT_ATTACHMENT_RETENTION_DAYS = 30


def _default_holo() -> dict[str, Any]:
    return {
        **HOLO_VOICE_DEFAULTS,
        "revision": 0,
        "updated_by": "",
        "provenance": {k: "default" for k in HOLO_VOICE_FIELDS},
        "migration": {"native": None, "browser": []},
    }


def _default_settings() -> dict[str, Any]:
    return {
        "crew": {
            "all_aboard_timeout_seconds": DEFAULT_CREW_ALL_ABOARD_TIMEOUT_SECONDS,
            "turn_timeout_seconds": DEFAULT_CREW_TURN_TIMEOUT_SECONDS,
        },
        "terminal_status": {
            "finished_display_seconds": DEFAULT_FINISHED_DISPLAY_SECONDS,
            "long_idle_after_seconds": DEFAULT_LONG_IDLE_AFTER_SECONDS,
            "thinking_timeout_seconds": DEFAULT_THINKING_TIMEOUT_SECONDS,
        },
        "pane_grid": dict(PANE_GRID_DEFAULTS),
        "gallery_settings": {
            "revision": 0,
            "terminal_bindings": {},
            "runtime_map": {},
        },
        "loop_engine": {
            "enabled": False,          # master switch — OFFLINE by default
            "auto_enroll": False,      # true => every new pane is keep-alive automatically
            # true => auto_enroll ALSO covers crew/train-owned role panes. Off by default: a role
            # pane idling at its composer is waiting its turn BY DESIGN (2026-07-17 ruling), and the
            # owning engine drives its recovery. On, the loop engine treats them like any other pane
            # — it still only ever acts on an on-screen error/limit banner.
            "auto_enroll_owned": False,
            "continue_word": "continue",
            "allowed_words": list(DEFAULT_LOOP_ENGINE_ALLOWED_WORDS),
            "enrolled_panes": [],      # opted-IN ids (auto_enroll off)
            "excluded_panes": [],      # opted-OUT ids (auto_enroll on)
            "dry_run": True,           # SAFE default: observe + log only; enabling never means armed
            "revision": 0,             # CAS guard for concurrent writes
        },
        # Holy Center — Local LLM (row 16): two INDEPENDENT operator lanes, both default ON
        # (operator decision — the stamp remains the real per-plan gate). planning gates the baker's
        # planning tools + Save-plan; crew_sending gates launch_crew execution. Read at CALL TIME
        # (Local_AI_Chat/lanes.py) so a toggle takes effect with no restart. The env var
        # HOLY_CENTER_ARM_LAUNCH=0 is a hard emergency FLOOR forcing crew_sending off (see
        # effective_holy_center); it is NOT persisted here.
        "holy_center": {
            "planning_enabled": True,
            "crew_sending_enabled": True,
        },
        # Suite services: whether a plain `suitectl start` — and the observatory restart, which
        # runs one after restarting — also brings up the voice services (vtt speech-to-text, the
        # voice sidecar, Chatterbox when installed). Default ON. Read by suite_control (services.
        # start_voice_setting); the installer installs them either way.
        "suite": {
            "start_voice": True,
        },
        # HologramChat speech settings — see HOLO_* above. revision bumps on every change so
        # the desktop app (which polls) can tell "changed" from "same"; provenance says who set
        # each value; migration records the one-time legacy imports and their conflicts.
        "holo": _default_holo(),
        # Wavefront — Local Soldier (item 12): two operator controls for the local-LLM soldier the
        # observatory spawns (actions.spawn_wavefront_pane). Both DEFAULT to today's behavior:
        #   * workspace "" => the spawner's built-in default (config.AGENT_SPAWN_CWD, ~/…/sandbox).
        #     A non-empty value is STORED tilde-contracted (item 11 — never persist the username) and
        #     the spawner cwd's it. The env override (AGENT_SPAWN_CWD) still wins for compat.
        #   * custom_commands [] => no extra commands (exactly today). Each entry is {name, command};
        #     delivered to the soldier as the WAVEFRONT_CUSTOM_COMMANDS JSON env var at spawn.
        # Release-jail card: two MORE controls, both defaulting to today's behavior (soldier stays
        # jailed):
        #   * release_from_jail False => bash exec stays approval-gated exactly as today. True is an
        #     explicit, warned operator choice; delivered as WAVEFRONT_RELEASE_JAIL="1"/"" and applies
        #     to the NEXT spawn only (running panes are untouched, same rule as workspace).
        #   * exec_allowlist [] => everything stays gated (today's behavior). A non-empty list lets the
        #     soldier's OWN bash tool run a matching command WITHOUT approval while still jailed;
        #     delivered as the WAVEFRONT_EXEC_ALLOWLIST JSON array. Matching is conservative and
        #     fail-closed — see gate/policy.py's exec_allowlist_matches.
        # Two-allowlists card: the allowlist becomes TWO lists (the Settings tick-grid's two columns)
        # plus a containment switch. All three still default to today's behavior:
        #   * exec_allowlist_released [] => a RELEASED soldier keeps blanket auto-approve, exactly as
        #     before this card (back-compat: shipping this may not change an existing released setup).
        #     Non-empty => ONLY matching commands auto-run once released; anything else falls back to
        #     the approval gate. Delivered as WAVEFRONT_EXEC_ALLOWLIST_RELEASED.
        #   * confine_exec_args True => an allowlisted command whose ARGUMENTS resolve outside the
        #     workspace falls back to the approval gate (WAVEFRONT_CONFINE_EXEC_ARGS="1"/"0"). This is
        #     the one deliberate behavior change for an operator who already has a non-empty in-jail
        #     list: it is the arbitrary-read hole the card exists to close, and it degrades to an
        #     approval prompt rather than a refusal.
        "wavefront": {
            "workspace": "",
            "custom_commands": [],
            "release_from_jail": False,
            "exec_allowlist": [],
            "exec_allowlist_released": [],
            "confine_exec_args": True,
        },
        # Conversation transcript source — see CHAT_TRANSCRIPT_SOURCES above. Applies to panes
        # spawned AFTER it is set; running panes are untouched by design (no mid-session switch).
        "chat_history": {
            "transcript_source": DEFAULT_CHAT_TRANSCRIPT_SOURCE,
        },
        # Screenshots in chat — see ATTACHMENT_RETENTION_DAYS. Read by attachment_store each time
        # its sweep runs, so a change applies with no restart.
        "attachments": {
            "sent_retention_days": DEFAULT_ATTACHMENT_RETENTION_DAYS,
        },
        # Agent spawn commands: {lane: {agent: command-string}} — ONLY overridden entries
        # (empty == every CLI spawns with its code default). See SPAWN_COMMAND_* above.
        "spawn_commands": {},
    }


def _coerce_seconds(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):          # true/false is not a duration (it used to store as 1/0)
        raise ValueError(f"{name} must be a number")
    try:
        seconds = int(round(float(value)))
    except (TypeError, ValueError, OverflowError) as exc:   # OverflowError: Infinity / "inf"
        raise ValueError(f"{name} must be a number") from exc
    if seconds < minimum:
        raise ValueError(f"{name} must be at least {minimum} seconds")
    if seconds > maximum:
        raise ValueError(f"{name} must be {maximum} seconds or less")
    return seconds


def _coerce_crew_timeout(value: Any) -> int:
    return _coerce_seconds(
        value, "all_aboard_timeout_seconds", 1, MAX_CREW_TIMEOUT_SECONDS)


def _coerce_crew_turn_timeout(value: Any) -> int:
    return _coerce_seconds(
        value, "turn_timeout_seconds", 1, MAX_CREW_TIMEOUT_SECONDS)


def _coerce_finished(value: Any) -> int:
    return _coerce_seconds(value, "finished_display_seconds", 1, 300)


def _coerce_long_idle(value: Any) -> int:
    return _coerce_seconds(value, "long_idle_after_seconds", 60, 24 * 60 * 60)


def _coerce_thinking(value: Any) -> int:
    return _coerce_seconds(value, "thinking_timeout_seconds", 5, 600)


def _coerce_pane_grid_int(value: Any, name: str) -> int:
    """Strict write coercion for an integer pane-grid knob."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"pane_grid.{name} must be an integer")
    minimum, maximum = PANE_GRID_RANGES[name]
    if value < minimum or value > maximum:
        raise ValueError(
            f"pane_grid.{name} must be between {minimum} and {maximum}")
    return value


def _coerce_detached_render(value: Any) -> str:
    if not isinstance(value, str) or value not in PANE_GRID_DETACHED_RENDERS:
        raise ValueError("pane_grid.detached_render must be one of "
                         + ", ".join(PANE_GRID_DETACHED_RENDERS))
    return value


def _normalize_pane_grid(raw: Any) -> dict[str, Any]:
    """Leniently load pane-grid settings, defaulting each invalid knob independently."""
    data = dict(PANE_GRID_DEFAULTS)
    if not isinstance(raw, dict):
        if raw is not None:
            log.warning("pane_grid is not a mapping, defaulting every knob")
        return data
    for name in PANE_GRID_RANGES:
        if name not in raw:
            continue
        try:
            data[name] = _coerce_pane_grid_int(raw.get(name), name)
        except ValueError:
            log.warning("pane_grid.%s %r is invalid, defaulting to %r",
                        name, raw.get(name), PANE_GRID_DEFAULTS[name])
    if "detached_render" in raw:
        try:
            data["detached_render"] = _coerce_detached_render(raw.get("detached_render"))
        except ValueError:
            log.warning("pane_grid.detached_render %r is invalid, defaulting to %r",
                        raw.get("detached_render"), PANE_GRID_DEFAULTS["detached_render"])
    return data


def _valid_target_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_TARGET_ID_RE.fullmatch(value))


def _valid_pane_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_PANE_ID_RE.fullmatch(value))


def _normalize_gallery_settings(raw: Any) -> dict[str, Any]:
    """Normalize gallery_settings from raw YAML, failing open with warnings."""
    result: dict[str, Any] = {"revision": 0, "terminal_bindings": {}, "runtime_map": {}}
    if not isinstance(raw, dict):
        return result
    revision = raw.get("revision", 0)
    if isinstance(revision, int) and not isinstance(revision, bool) and revision >= 0:
        result["revision"] = revision
    else:
        log.warning("gallery_settings.revision is invalid, defaulting to 0")

    bindings_raw = raw.get("terminal_bindings")
    if bindings_raw is not None:
        if not isinstance(bindings_raw, dict):
            log.warning("gallery_settings.terminal_bindings is not a mapping, ignoring")
        else:
            bindings: dict[str, str] = {}
            seen_panes: set[str] = set()
            for target_id, pane_id in bindings_raw.items():
                if not _valid_target_id(target_id):
                    log.warning("gallery_settings: ignoring invalid target_id %r", target_id)
                    continue
                if not _valid_pane_id(pane_id):
                    log.warning("gallery_settings: ignoring invalid pane_id %r for target %r",
                                pane_id, target_id)
                    continue
                if pane_id in seen_panes:
                    log.warning("gallery_settings: ignoring duplicate pane_id %r for target %r "
                                "(one-to-one rule violated in YAML)", pane_id, target_id)
                    continue
                seen_panes.add(pane_id)
                bindings[target_id] = pane_id
            result["terminal_bindings"] = bindings

    runtime_raw = raw.get("runtime_map")
    if runtime_raw is not None:
        if not isinstance(runtime_raw, dict):
            log.warning("gallery_settings.runtime_map is not a mapping, ignoring")
        else:
            rm: dict[str, str] = {}
            for runtime, target_id in runtime_raw.items():
                if not _valid_target_id(runtime):
                    log.warning("gallery_settings.runtime_map: invalid runtime name %r, skipping",
                                runtime)
                    continue
                if not _valid_target_id(target_id):
                    log.warning("gallery_settings.runtime_map: invalid target_id %r for %r, skipping",
                                target_id, runtime)
                    continue
                rm[runtime] = target_id
            result["runtime_map"] = rm

    return result


def _normalize(raw: Any) -> dict[str, Any]:
    data = _default_settings()
    if not isinstance(raw, dict):
        return data
    crew = raw.get("crew") or {}
    if isinstance(crew, dict) and "all_aboard_timeout_seconds" in crew:
        data["crew"]["all_aboard_timeout_seconds"] = _coerce_crew_timeout(
            crew.get("all_aboard_timeout_seconds")
        )
    if isinstance(crew, dict) and "turn_timeout_seconds" in crew:
        data["crew"]["turn_timeout_seconds"] = _coerce_crew_turn_timeout(
            crew.get("turn_timeout_seconds")
        )
    terminal = raw.get("terminal_status") or {}
    if isinstance(terminal, dict):
        fields = (
            ("finished_display_seconds", _coerce_finished),
            ("long_idle_after_seconds", _coerce_long_idle),
            ("thinking_timeout_seconds", _coerce_thinking),
        )
        for field, coerce in fields:
            if field in terminal:
                data["terminal_status"][field] = coerce(terminal.get(field))
    pane_grid_raw = raw.get("pane_grid")
    if pane_grid_raw is not None:
        data["pane_grid"] = _normalize_pane_grid(pane_grid_raw)
    gallery_raw = raw.get("gallery_settings")
    if gallery_raw is not None:
        data["gallery_settings"] = _normalize_gallery_settings(gallery_raw)
    loop_raw = raw.get("loop_engine")
    if loop_raw is not None:
        data["loop_engine"] = _normalize_loop_engine(loop_raw)
    holy_raw = raw.get("holy_center")
    if holy_raw is not None:
        data["holy_center"] = _normalize_holy_center(holy_raw)
    suite_raw = raw.get("suite")
    if isinstance(suite_raw, dict) and isinstance(suite_raw.get("start_voice"), bool):
        data["suite"]["start_voice"] = suite_raw["start_voice"]
    holo_raw = raw.get("holo")
    if holo_raw is not None:
        data["holo"] = _normalize_holo(holo_raw)
    wavefront_raw = raw.get("wavefront")
    if wavefront_raw is not None:
        data["wavefront"] = _normalize_wavefront(wavefront_raw)
    chat_raw = raw.get("chat_history")
    if chat_raw is not None:
        data["chat_history"] = _normalize_chat_history(chat_raw)
    attach_raw = raw.get("attachments")
    if attach_raw is not None:
        data["attachments"] = _normalize_attachments(attach_raw)
    spawn_raw = raw.get("spawn_commands")
    if spawn_raw is not None:
        data["spawn_commands"] = _normalize_spawn_commands(spawn_raw)
    return data


def _coerce_holo_field(name: str, value: Any) -> Any:
    """Validate one HologramChat speech value; raises ValueError naming the allowed set."""
    if name == "tts_engine":
        if value not in HOLO_TTS_ENGINES:
            raise ValueError("holo.tts_engine must be one of " + ", ".join(HOLO_TTS_ENGINES))
        return value
    if name == "stt_engine":
        if value not in HOLO_STT_ENGINES:
            raise ValueError("holo.stt_engine must be \"\" (service default) or one of "
                             + ", ".join(e for e in HOLO_STT_ENGINES if e))
        return value
    if name == "silence_ms":
        # bool is an int subclass; "3000" from a hand-edited file is accepted on LOAD only
        if isinstance(value, bool) or not isinstance(value, int) \
                or value not in HOLO_SILENCE_MS_CHOICES:
            raise ValueError("holo.silence_ms must be one of "
                             + ", ".join(str(v) for v in HOLO_SILENCE_MS_CHOICES))
        return value
    raise ValueError(f"unknown holo setting {name!r}")


def _normalize_holo(raw: Any) -> dict[str, Any]:
    """Normalize the HologramChat speech block, failing safe to the defaults (never raises).

    Lenient on load, strict on write. A retired ``talk_mode`` key is simply not carried
    forward, so the next save drops it from the file — it can never reactivate anything."""
    data = _default_holo()
    if not isinstance(raw, dict):
        return data
    for name in HOLO_VOICE_FIELDS:
        if name not in raw:
            continue
        try:
            data[name] = _coerce_holo_field(name, raw.get(name))
        except ValueError:
            log.warning("holo.%s %r is invalid, using %r", name, raw.get(name),
                        HOLO_VOICE_DEFAULTS[name])
    rev = raw.get("revision")
    if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 0:
        data["revision"] = rev
    if raw.get("updated_by") in HOLO_UPDATED_BY:
        data["updated_by"] = raw["updated_by"]
    prov = raw.get("provenance") if isinstance(raw.get("provenance"), dict) else {}
    for name in HOLO_VOICE_FIELDS:
        if prov.get(name) in HOLO_PROVENANCE:
            data["provenance"][name] = prov[name]
        elif name in raw and data[name] == raw.get(name):
            # a valid value saved WITHOUT provenance (a hand-edited file, or one written
            # before provenance existed) is a canonical choice: it outranks every legacy
            # import, exactly like an operator save
            data["provenance"][name] = "operator"
    mig = raw.get("migration")
    if isinstance(mig, dict):
        if isinstance(mig.get("native"), dict):
            data["migration"]["native"] = dict(mig["native"])
        if isinstance(mig.get("browser"), list):
            data["migration"]["browser"] = [dict(r) for r in mig["browser"]
                                            if isinstance(r, dict)][-HOLO_BROWSER_IMPORTS_KEPT:]
        if isinstance(mig.get("retired_talk_mode"), str):
            data["migration"]["retired_talk_mode"] = mig["retired_talk_mode"]
    if raw.get("talk_mode") not in (None, "") \
            and not data["migration"].get("retired_talk_mode"):
        # remembered (for the record and the Settings note), never acted on
        data["migration"]["retired_talk_mode"] = str(raw["talk_mode"])
    return data


def _normalize_holy_center(raw: Any) -> dict[str, Any]:
    """Normalize the holy_center lanes, failing open to default-ON (never raises).

    A missing key or a non-mapping block yields both lanes ON — the documented
    fresh-install default. Any truthy/falsey value is coerced to a bool.
    """
    data = _default_settings()["holy_center"]
    if not isinstance(raw, dict):
        return data
    if "planning_enabled" in raw:
        data["planning_enabled"] = bool(raw.get("planning_enabled"))
    if "crew_sending_enabled" in raw:
        data["crew_sending_enabled"] = bool(raw.get("crew_sending_enabled"))
    return data


def _normalize_chat_history(raw: Any) -> dict[str, Any]:
    """Normalize the chat_history block, failing safe to "screen" (never raises).

    Lenient on load, strict on write — the house rule. An unrecognised value means a
    hand-edited file or a downgrade; either way the safe source is the one that has
    always worked, so it warns and defaults rather than blocking the load.
    """
    data = _default_settings()["chat_history"]
    if not isinstance(raw, dict):
        return data
    src = raw.get("transcript_source")
    if isinstance(src, str) and src in CHAT_TRANSCRIPT_SOURCES:
        data["transcript_source"] = src
    elif src is not None:
        log.warning("chat_history.transcript_source %r is invalid, defaulting to %r",
                    src, DEFAULT_CHAT_TRANSCRIPT_SOURCE)
    return data


def _normalize_attachments(raw: Any) -> dict[str, Any]:
    """Normalize the attachments block, failing safe to the 30-day default (never raises).

    Lenient on load, strict on write: a hand-edited value outside 7 / 30 / 90 warns and keeps the
    default rather than blocking the load (and never silently deletes sooner than the operator
    could have chosen)."""
    data = _default_settings()["attachments"]
    if not isinstance(raw, dict):
        return data
    days = raw.get("sent_retention_days")
    if isinstance(days, int) and not isinstance(days, bool) and days in ATTACHMENT_RETENTION_DAYS:
        data["sent_retention_days"] = days
    elif days is not None:
        log.warning("attachments.sent_retention_days %r is invalid, defaulting to %r",
                    days, DEFAULT_ATTACHMENT_RETENTION_DAYS)
    return data


def chat_transcript_source() -> str:
    """The Conversation transcript source a pane spawned NOW would get: "screen" | "provider".

    Read at SPAWN TIME only — the value a pane starts with is the value it keeps. Nothing else
    may consult this mid-session; that is the no-switching rule, enforced by where this is called
    rather than by a lock.
    """
    return load()["chat_history"]["transcript_source"]


def _contract_wavefront_workspace(raw: str) -> str:
    """Tilde-contract a workspace path for STORAGE/DISPLAY — never persist the operator's username
    (item 11 house rule). Empty string passes through: it means "use the spawner default".

    Best-effort and NON-raising: a shape the item-11 contractor refuses (``~`` alone, a ``..`` escape,
    a non-string) is returned stripped so the exists badge can flag it rather than blocking the save.
    """
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    try:
        from Local_AI_Chat.spec_schema import contract_repo_path
        return contract_repo_path(s)
    except Exception:  # noqa: BLE001 — SpecPathError or an import hiccup: keep the raw, let the badge warn
        return s


def _coerce_custom_commands(raw: Any) -> list[dict[str, str]]:
    """STRICT validation for the SAVE path: raise ValueError on any empty name/line, bad name shape,
    duplicate name, or over-limit. Returns the cleaned ``[{name, command}]`` list (order preserved).

    Empty list is valid (== today's behavior). Names are slash-command tokens; command lines are kept
    verbatim (only stripped of surrounding whitespace) so the operator sees exactly what will run.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("custom_commands must be a list")
    if len(raw) > _WAVEFRONT_CMD_MAX:
        raise ValueError(f"too many custom commands (max {_WAVEFRONT_CMD_MAX})")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"custom_commands[{i}] must be an object with name + command")
        name = str(item.get("name", "")).strip()
        command = str(item.get("command", "")).strip()
        if not name:
            raise ValueError(f"custom_commands[{i}]: name is empty")
        if not command:
            raise ValueError(f"custom command {name!r}: command line is empty")
        if not _WAVEFRONT_CMD_NAME_RE.fullmatch(name):
            raise ValueError(
                f"custom command name {name!r} is invalid — use letters/digits/_/- (no spaces), "
                "1-40 chars; it is invoked as /<name>"
            )
        if len(command) > _WAVEFRONT_CMD_LINE_MAX:
            raise ValueError(f"custom command {name!r}: command line is too long "
                             f"(max {_WAVEFRONT_CMD_LINE_MAX} chars)")
        if name in seen:
            raise ValueError(f"duplicate custom command name {name!r}")
        seen.add(name)
        out.append({"name": name, "command": command})
    return out


def _clean_custom_commands(raw: Any) -> list[dict[str, str]]:
    """LENIENT normalization for the LOAD path: drop any invalid/empty/duplicate entry with a warning
    (never raises) so a hand-edited YAML can't crash load. Mirrors _coerce_custom_commands' rules."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw[:_WAVEFRONT_CMD_MAX]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        command = str(item.get("command", "")).strip()
        if not name or not command or not _WAVEFRONT_CMD_NAME_RE.fullmatch(name) \
                or len(command) > _WAVEFRONT_CMD_LINE_MAX or name in seen:
            log.warning("wavefront: dropping invalid custom command %r", item)
            continue
        seen.add(name)
        out.append({"name": name, "command": command})
    return out


def _coerce_exec_allowlist(raw: Any) -> list[str]:
    """STRICT validation for the SAVE path (release-jail card): raise ValueError on a non-list, an
    empty/over-long/duplicate entry, or over-limit. Mirrors the custom-commands bounds (same count and
    per-entry length caps) since the operator spec calls for the same size discipline; entries are free
    text (a command prefix or an exact full line) with no name-token shape to enforce.

    Empty list is valid (== today's behavior, everything stays approval-gated)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("exec_allowlist must be a list")
    if len(raw) > _WAVEFRONT_CMD_MAX:
        raise ValueError(f"too many allowlist entries (max {_WAVEFRONT_CMD_MAX})")
    out: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, str):
            raise ValueError(f"exec_allowlist[{i}] must be a string")
        entry = item.strip()
        if not entry:
            raise ValueError(f"exec_allowlist[{i}]: entry is empty")
        if len(entry) > _WAVEFRONT_CMD_LINE_MAX:
            raise ValueError(f"exec_allowlist[{i}]: entry is too long "
                             f"(max {_WAVEFRONT_CMD_LINE_MAX} chars)")
        if entry in seen:
            raise ValueError(f"duplicate allowlist entry {entry!r}")
        seen.add(entry)
        out.append(entry)
    return out


def _clean_exec_allowlist(raw: Any) -> list[str]:
    """LENIENT normalization for the LOAD path: drop any invalid/empty/duplicate entry with a warning
    (never raises) so a hand-edited YAML can't crash load. Mirrors _coerce_exec_allowlist's rules."""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw[:_WAVEFRONT_CMD_MAX]:
        if not isinstance(item, str):
            log.warning("wavefront: dropping invalid exec_allowlist entry %r", item)
            continue
        entry = item.strip()
        if not entry or len(entry) > _WAVEFRONT_CMD_LINE_MAX or entry in seen:
            log.warning("wavefront: dropping invalid exec_allowlist entry %r", item)
            continue
        seen.add(entry)
        out.append(entry)
    return out


def _normalize_wavefront(raw: Any) -> dict[str, Any]:
    """Normalize the wavefront block, failing open (never raises) — a missing/bad block yields the
    default (workspace "", no custom commands, jailed, no allowlist == today's behavior)."""
    data = _default_settings()["wavefront"]
    if not isinstance(raw, dict):
        return data
    if "workspace" in raw:
        data["workspace"] = _contract_wavefront_workspace(raw.get("workspace"))
    if "custom_commands" in raw:
        data["custom_commands"] = _clean_custom_commands(raw.get("custom_commands"))
    if "release_from_jail" in raw:
        data["release_from_jail"] = bool(raw.get("release_from_jail"))
    if "exec_allowlist" in raw:
        data["exec_allowlist"] = _clean_exec_allowlist(raw.get("exec_allowlist"))
    if "exec_allowlist_released" in raw:
        data["exec_allowlist_released"] = _clean_exec_allowlist(raw.get("exec_allowlist_released"))
    if "confine_exec_args" in raw:
        data["confine_exec_args"] = bool(raw.get("confine_exec_args"))
    return data


def _normalize_loop_engine(raw: Any) -> dict[str, Any]:
    """Normalize the loop_engine block, failing open with warnings (never raises on bad YAML)."""
    data = _default_settings()["loop_engine"]
    if not isinstance(raw, dict):
        return data
    data["enabled"] = bool(raw.get("enabled", False))
    data["auto_enroll"] = bool(raw.get("auto_enroll", False))
    data["auto_enroll_owned"] = bool(raw.get("auto_enroll_owned", False))  # absent → owned panes stay out
    data["dry_run"] = bool(raw.get("dry_run", True))   # absent → observe-only (never silently armed)
    # allowed_words: short strings of ONLY letters/digits/underscore/space — this is the single
    # dangerous capability, so a word carrying shell metacharacters / an injected instruction is
    # rejected outright (it is typed verbatim with enter=True). "continue" is force-included.
    aw = raw.get("allowed_words")
    if isinstance(aw, list):
        words = []
        for w in aw:
            if isinstance(w, str) and _LOOP_WORD_RE.fullmatch(w.strip()):
                words.append(w.strip())
            elif w:
                log.warning("loop_engine: rejecting unsafe allowed_word %r", w)
        if "continue" not in words:
            words.insert(0, "continue")
        data["allowed_words"] = words or list(DEFAULT_LOOP_ENGINE_ALLOWED_WORDS)
    # continue_word must be a member of allowed_words, else fall back.
    word = raw.get("continue_word")
    if isinstance(word, str) and word in data["allowed_words"]:
        data["continue_word"] = word
    else:
        if word not in (None, "continue"):
            log.warning("loop_engine.continue_word %r not in allowed_words, defaulting to 'continue'", word)
        data["continue_word"] = "continue"
    # pane id lists: validated SYNTACTICALLY only; never pruned (stale ids are inert, the live set is
    # computed at read time, and pruning during a ptyd blip would erase real choices).
    for key in ("enrolled_panes", "excluded_panes"):
        ids = raw.get(key)
        if isinstance(ids, list):
            data[key] = [p for p in ids if _valid_pane_id(p)]
    rev = raw.get("revision", 0)
    try:
        data["revision"] = max(0, int(rev))
    except (TypeError, ValueError):
        log.warning("loop_engine.revision invalid, defaulting to 0")
        data["revision"] = 0
    return data


def _load_raw() -> dict[str, Any]:
    """Load the raw YAML dict (or {} if absent/invalid)."""
    path = settings_path()
    if not path.exists():
        return {}
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        log.warning("operator_settings: could not read YAML (%s)", exc)
        return {}


def load() -> dict[str, Any]:
    path = settings_path()
    if not path.exists():
        return _default_settings()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return _normalize(raw)


def env_override_timeout_seconds() -> int | None:
    raw = os.environ.get("OBSERVATORY_CREW_ALL_ABOARD_S")
    if raw in (None, ""):
        return None
    return _coerce_crew_timeout(raw)


def _env_seconds(name: str, coerce) -> int | None:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return None
    return coerce(raw)


def effective_timeout_seconds() -> int:
    env_value = env_override_timeout_seconds()
    if env_value is not None:
        return env_value
    return int(load()["crew"]["all_aboard_timeout_seconds"])


def effective_crew_turn_timeout_seconds() -> int:
    env_value = _env_seconds(
        "OBSERVATORY_CREW_TURN_TIMEOUT_S", _coerce_crew_turn_timeout)
    if env_value is not None:
        return env_value
    return int(load()["crew"]["turn_timeout_seconds"])


def effective_terminal_status() -> dict[str, int]:
    saved = load()["terminal_status"]
    return {
        "finished_display_seconds": _env_seconds(
            "OBSERVATORY_FINISHED_DISPLAY_S", _coerce_finished
        ) or int(saved["finished_display_seconds"]),
        "long_idle_after_seconds": _env_seconds(
            "OBSERVATORY_LONG_IDLE_S", _coerce_long_idle
        ) or int(saved["long_idle_after_seconds"]),
        "thinking_timeout_seconds": _env_seconds(
            "OBSERVATORY_THINKING_TIMEOUT_S", _coerce_thinking
        ) or int(saved["thinking_timeout_seconds"]),
    }


def effective_gallery_settings() -> dict[str, Any]:
    """Read-only resolved gallery settings (bindings dict and revision)."""
    return load()["gallery_settings"]


def holy_center_env_floor() -> bool:
    """True when the emergency floor ``HOLY_CENTER_ARM_LAUNCH=0`` is set.

    Only the literal string ``"0"`` engages the floor (forces crew-sending OFF at
    boot regardless of the saved setting). Any other value — unset, ``"1"``, etc. —
    leaves the setting in charge, so a legacy ``=1`` from the old arming scheme is
    simply inert (the lane already defaults ON).
    """
    return os.environ.get("HOLY_CENTER_ARM_LAUNCH") == "0"


def native_holo_config_path() -> Path:
    """The desktop app's own config.json — read ONLY as one-time migration input.
    ``OBSERVATORY_HOLO_NATIVE_CONFIG`` redirects it (the test suite points it at a tmp path
    so an operator's real desktop config can never leak into a test's settings file)."""
    override = os.environ.get("OBSERVATORY_HOLO_NATIVE_CONFIG")
    if override:
        return Path(override)
    from heads import config as heads_config      # same XDG resolution the app uses
    return Path(heads_config.config_path())


def _read_native_holo_values() -> tuple[dict[str, Any], str]:
    """(audio values worth importing, error) from the desktop app's config.json.

    An empty engine means "never chosen" and the shipped 3000 ms pause carries no
    information either, so neither counts as a choice to import."""
    import json
    path = native_holo_config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, ""
    except Exception as exc:  # noqa: BLE001 — a corrupt native file is reported, not fatal
        return {}, f"unreadable: {exc}"
    audio = raw.get("audio") if isinstance(raw, dict) else None
    if not isinstance(audio, dict):
        return {}, ""
    values: dict[str, Any] = {}
    for name in HOLO_VOICE_FIELDS:
        value = audio.get(name)
        if value in (None, "") or (name == "silence_ms"
                                   and value == HOLO_VOICE_DEFAULTS["silence_ms"]):
            continue
        values[name] = value
    return values, ""


def _merge_legacy(data: dict[str, Any], source: str, values: dict[str, Any],
                  now: str) -> dict[str, Any]:
    """Apply one legacy source to ``data["holo"]`` in place; returns the migration record.

    The rule is the card's: an existing canonical value wins. A legacy value is imported only
    while its field still holds the shipped default; otherwise a DIFFERENT legacy value is a
    recorded conflict (kept value, its provenance, the rejected legacy value) and changes
    nothing. Invalid legacy values are recorded as rejected.

    A legacy CHOICE that happens to equal the shipped default (native ``tts_engine: kokoro``)
    is still a choice: the field takes that source's provenance, so a later lower-precedence
    source (a stale browser) is a recorded conflict instead of silently replacing it. An empty
    engine is never a choice (it means "never chosen" / service default)."""
    holo = data["holo"]
    rec: dict[str, Any] = {"at": now, "imported": {}, "conflicts": {}, "rejected": {},
                           "matched": []}
    for name in HOLO_VOICE_FIELDS:
        if name not in values:
            continue
        legacy = values[name]
        if name == "silence_ms" and isinstance(legacy, str) and legacy.isdigit():
            legacy = int(legacy)
        try:
            legacy = _coerce_holo_field(name, legacy)
        except ValueError as exc:
            rec["rejected"][name] = {"value": values[name], "why": str(exc)}
            continue
        if legacy == holo[name]:
            rec["matched"].append(name)
            if holo["provenance"].get(name, "default") == "default" and legacy != "":
                holo["provenance"][name] = source
        elif holo["provenance"].get(name, "default") == "default":
            rec["imported"][name] = {"value": legacy, "replaced_default": holo[name]}
            holo[name] = legacy
            holo["provenance"][name] = source
        else:
            rec["conflicts"][name] = {"legacy": legacy, "kept": holo[name],
                                      "kept_from": holo["provenance"].get(name, "default")}
    if rec["imported"]:
        holo["revision"] = int(holo.get("revision") or 0) + 1
    return rec


def _now_iso() -> str:
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _migrate_native_locked(data: dict[str, Any]) -> bool:
    """Run the native import once (caller holds the lock). True when ``data`` changed."""
    if data["holo"]["migration"].get("native") is not None:
        return False
    values, error = _read_native_holo_values()
    rec = _merge_legacy(data, "native", values, _now_iso())
    rec["source_path"] = str(native_holo_config_path())
    if error:
        rec["error"] = error
    data["holo"]["migration"]["native"] = rec
    return True


def ensure_holo_voice_migrated() -> None:
    """The explicit, idempotent native migration: import the desktop app's legacy
    ``audio.tts_engine`` / ``stt_engine`` / ``silence_ms`` ONCE per settings file, before the
    first canonical read. Never raises — a failure is logged and retried on the next read."""
    try:
        with _SETTINGS_LOCK:
            data = load()
            if _migrate_native_locked(data):
                _atomic_write(settings_path(), data)
    except Exception as exc:  # noqa: BLE001
        log.warning("holo voice native migration failed (%s)", exc)


def import_browser_holo_voice(values: Any) -> dict[str, Any]:
    """One browser's legacy localStorage values (web Settings posts them once, then clears
    them). Native migration always runs first, so the order is deterministic: canonical >
    desktop config > browser > default. Returns this import's record."""
    if not isinstance(values, dict):
        raise ValueError("holo_legacy_import.values must be an object")
    clean = {k: values[k] for k in HOLO_VOICE_FIELDS if k in values}
    unknown = sorted(set(values) - set(HOLO_VOICE_FIELDS))
    with _SETTINGS_LOCK:
        data = load()
        _migrate_native_locked(data)
        rec = _merge_legacy(data, "browser", clean, _now_iso())
        if unknown:
            rec["ignored_keys"] = unknown
        browser = data["holo"]["migration"].setdefault("browser", [])
        browser.append(rec)
        del browser[:-HOLO_BROWSER_IMPORTS_KEPT]
        _atomic_write(settings_path(), data)
    return rec


def effective_holo_voice() -> dict[str, Any]:
    """The canonical HologramChat speech settings plus who set them and any unresolved
    migration conflicts — the one read every surface uses. Runs the native migration first."""
    ensure_holo_voice_migrated()
    holo = _default_holo()
    try:
        holo = load()["holo"]
    except Exception as exc:  # noqa: BLE001 — a broken store reads as the defaults
        log.warning("holo voice settings unreadable (%s)", exc)
    retired = str((holo.get("migration") or {}).get("retired_talk_mode") or "")
    conflicts = []
    mig = holo.get("migration") or {}
    for source, recs in (("native", [mig.get("native")]), ("browser", mig.get("browser") or [])):
        for rec in recs:
            for name, c in ((rec or {}).get("conflicts") or {}).items():
                if holo.get(name) == c.get("kept"):      # still the value that won
                    conflicts.append({"field": name, "source": source, "at": rec.get("at"),
                                      **c})
    return {
        "ok": True,
        **{k: holo[k] for k in HOLO_VOICE_FIELDS},
        "revision": holo.get("revision", 0),
        "updated_by": holo.get("updated_by", ""),
        "provenance": dict(holo.get("provenance") or {}),
        "conflicts": conflicts,
        "retired_talk_mode": retired,
        "choices": {"tts_engine": list(HOLO_TTS_ENGINES),
                    "stt_engine": list(HOLO_STT_ENGINES),
                    "silence_ms": list(HOLO_SILENCE_MS_CHOICES)},
    }


def effective_holy_center() -> dict[str, Any]:
    """Resolved Holy Center lanes, applying the emergency floor.

    Returns the two effective booleans plus enough context for the UI to explain a
    forced-off state:
      * ``planning_enabled`` / ``crew_sending_enabled`` — what code should honor NOW;
      * ``crew_sending_setting`` — the saved value before the floor;
      * ``env_floor`` — whether ``HOLY_CENTER_ARM_LAUNCH=0`` forced sending off.
    The floor can only ever turn sending OFF; it never turns a disabled lane on.
    """
    saved = load()["holy_center"]
    planning = bool(saved["planning_enabled"])
    sending_setting = bool(saved["crew_sending_enabled"])
    floor = holy_center_env_floor()
    return {
        "planning_enabled": planning,
        "crew_sending_enabled": sending_setting and not floor,
        "crew_sending_setting": sending_setting,
        "env_floor": floor,
    }


def _describe_wavefront_workspace(raw: str, *, source: str, env_override: bool) -> dict[str, Any]:
    """Resolve one candidate workspace path into the shape the spawner + UI need:
      * ``path``    — the ABSOLUTE, ``~``-expanded path (what ptyd cwd's the pane to; expansion uses
                      the RUNTIME operator's home — the sanctioned per-PC resolution, item 11);
      * ``display`` — the tilde-contracted form (never shows the username on the Settings page);
      * ``exists``  — whether that absolute path is a directory NOW (the no-match-no-go badge);
      * ``source``  — env | setting | default;
      * ``env_override`` — True when AGENT_SPAWN_CWD forced this (the UI notes it, like other fields).
    """
    display = _contract_wavefront_workspace(raw) or (raw or "")
    expanded = os.path.abspath(os.path.expanduser(display or (raw or "")))
    return {
        "path": expanded,
        "display": display,
        "exists": os.path.isdir(expanded),
        "source": source,
        "env_override": bool(env_override),
    }


def effective_wavefront_workspace() -> dict[str, Any]:
    """The workspace a NEW wavefront pane will spawn in. Precedence (item 12):
        env AGENT_SPAWN_CWD  >  saved Settings value  >  the spawner default (config.AGENT_SPAWN_CWD).
    The env override still wins for compat; a saved value only applies when the env is unset."""
    env_ws = os.environ.get("AGENT_SPAWN_CWD")
    if env_ws not in (None, ""):
        return _describe_wavefront_workspace(env_ws, source="env", env_override=True)
    saved = load()["wavefront"]["workspace"]
    if isinstance(saved, str) and saved.strip():
        return _describe_wavefront_workspace(saved, source="setting", env_override=False)
    try:
        from observatory import config as _config
        default_cwd = _config.AGENT_SPAWN_CWD
    except Exception:  # noqa: BLE001 — config import should never fail, but never block a settings read
        default_cwd = str(ROOT / "sandbox")
    return _describe_wavefront_workspace(default_cwd, source="default", env_override=False)


def effective_wavefront_custom_commands() -> list[dict[str, str]]:
    """The validated ``[{name, command}]`` custom commands a NEW wavefront pane receives (empty ==
    today's behavior). Read from the saved settings; the spawner JSON-encodes this into the
    WAVEFRONT_CUSTOM_COMMANDS env var."""
    return list(load()["wavefront"]["custom_commands"])


def effective_wavefront_release_from_jail() -> bool:
    """Whether the NEXT wavefront spawn should release exec from the approval gate (default False ==
    today's jailed behavior). Read from the saved settings; the spawner turns this into the fixed-key
    WAVEFRONT_RELEASE_JAIL env var."""
    return bool(load()["wavefront"]["release_from_jail"])


def effective_wavefront_exec_allowlist() -> list[str]:
    """The validated exec-allowlist entries a NEW wavefront pane receives (empty == today's behavior,
    every command stays approval-gated). Read from the saved settings; the spawner JSON-encodes this
    into the WAVEFRONT_EXEC_ALLOWLIST env var."""
    return list(load()["wavefront"]["exec_allowlist"])


def effective_wavefront_exec_allowlist_released() -> list[str]:
    """The validated OUT-OF-JAIL allowlist a NEW wavefront pane receives (two-allowlists card). Empty
    == a released soldier keeps today's blanket auto-approve; non-empty is a CEILING on it. The
    spawner JSON-encodes this into WAVEFRONT_EXEC_ALLOWLIST_RELEASED."""
    return list(load()["wavefront"]["exec_allowlist_released"])


def effective_wavefront_confine_exec_args() -> bool:
    """Whether an allowlisted command's arguments must resolve inside the workspace (default True).
    Delivered as WAVEFRONT_CONFINE_EXEC_ARGS "1"/"0"."""
    return bool(load()["wavefront"]["confine_exec_args"])


def wavefront_exec_catalog() -> list[dict[str, Any]]:
    """The vetted command CATALOG the Settings tick-grid renders — imported from the soldier's own
    ``holo_army.wavefront.gate.catalog`` so the ⚠ escape-class marking has exactly ONE source of
    truth (the browser never carries its own copy of which commands are dangerous).

    Imported lazily and best-effort, mirroring how the soldier imports the observatory: the two
    packages are siblings under the suite root, and the Settings page must still render (grid empty,
    saved lists intact) if holo_army is genuinely absent from the path."""
    try:
        from holo_army.wavefront.gate import catalog as _catalog
    except Exception:  # noqa: BLE001
        try:
            import sys
            suite_root = Path(__file__).resolve().parents[2]
            if str(suite_root) not in sys.path:
                sys.path.insert(0, str(suite_root))
            from holo_army.wavefront.gate import catalog as _catalog
        except Exception as exc:  # noqa: BLE001
            log.warning("wavefront: exec catalog unavailable (%s); Settings grid will be empty", exc)
            return []
    return _catalog.catalog_payload()


def wavefront_exec_safe_defaults() -> list[str]:
    """The one-click "tick the safe defaults" set for the IN-JAIL box (same single source as the
    catalog). Offered as a button — NEVER auto-inserted: default-empty must keep meaning today's
    behavior exactly."""
    try:
        from holo_army.wavefront.gate import catalog as _catalog
    except Exception:  # noqa: BLE001
        wavefront_exec_catalog()   # best-effort sys.path fix, then retry once
        try:
            from holo_army.wavefront.gate import catalog as _catalog
        except Exception:  # noqa: BLE001
            return []
    return list(_catalog.SAFE_DEFAULTS)


def wavefront_exec_escape_flags(entries: list[str]) -> dict[str, bool]:
    """``{entry: is_escape_class}`` for arbitrary (typically operator-typed, non-catalog) entries,
    decided by the SAME ``catalog.is_escape_class`` rule the catalog itself is marked with — so a
    hand-added ``curl`` gets the ⚠ marker exactly like the catalog one and the browser never carries
    its own copy of the rule. Unknown-on-import ⇒ ⚠ for everything (fail-closed: an unmarked
    dangerous row is the failure mode this card exists to prevent)."""
    try:
        from holo_army.wavefront.gate import catalog as _catalog
    except Exception:  # noqa: BLE001
        wavefront_exec_catalog()   # best-effort sys.path fix, then retry once
        try:
            from holo_army.wavefront.gate import catalog as _catalog
        except Exception:  # noqa: BLE001
            return {e: True for e in entries}
    return {e: _catalog.is_escape_class(e) for e in entries}


def effective_wavefront() -> dict[str, Any]:
    """Resolved Wavefront block for the Settings UI: the effective workspace (path/display/exists/
    source/env_override) + the saved custom commands + the built-in default workspace display +
    the exec CATALOG and safe-defaults the tick-grid renders."""
    try:
        from observatory import config as _config
        default_display = _contract_wavefront_workspace(_config.AGENT_SPAWN_CWD)
    except Exception:  # noqa: BLE001
        default_display = ""
    return {
        "workspace": effective_wavefront_workspace(),
        "custom_commands": effective_wavefront_custom_commands(),
        "default_workspace_display": default_display,
        "release_from_jail": effective_wavefront_release_from_jail(),
        "exec_allowlist": effective_wavefront_exec_allowlist(),
        "exec_allowlist_released": effective_wavefront_exec_allowlist_released(),
        "confine_exec_args": effective_wavefront_confine_exec_args(),
        "exec_catalog": wavefront_exec_catalog(),
        "exec_safe_defaults": wavefront_exec_safe_defaults(),
        "exec_escape_flags": wavefront_exec_escape_flags(
            sorted(set(effective_wavefront_exec_allowlist())
                   | set(effective_wavefront_exec_allowlist_released()))),
    }


def apply_to_config(config_module=None) -> int:
    if config_module is None:
        from observatory import config as config_module
    seconds = effective_timeout_seconds()
    terminal = effective_terminal_status()
    config_module.CREW_ALL_ABOARD_S = float(seconds)
    # ONE operator knob drives BOTH turn limits. The idle timer is the real limit (it
    # resets on progress); the hard cap is the runaway backstop. Leaving the hard cap at
    # its old 60min while the operator raises the idle limit would silently re-kill the
    # long turn the operator just asked to allow, so they move together.
    turn_seconds = effective_crew_turn_timeout_seconds()
    config_module.CREW_TURN_IDLE_TIMEOUT_S = float(turn_seconds)
    config_module.CREW_TURN_TIMEOUT_S = float(turn_seconds)
    config_module.FINISHED_DISPLAY_S = float(terminal["finished_display_seconds"])
    config_module.LONG_IDLE_S = float(terminal["long_idle_after_seconds"])
    config_module.THINKING_TIMEOUT_S = float(terminal["thinking_timeout_seconds"])
    return seconds


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    """Write *data* to *path* atomically via a unique temp file + os.replace.

    Uses mkstemp (unique name, same directory as target) so concurrent callers
    cannot trample each other's temp content before os.replace fires.

    PRESERVES unknown top-level keys already in the file: ``data`` holds only the
    normalizer-known blocks, but other writers own keys this module has never heard
    of (``crew_train`` — conveyor_engine.settings merges it into the raw YAML on
    purpose). Writing ``data`` alone deleted those keys — proven live 2026-07-17,
    when a loop_engine Settings save silently disarmed the whole crew train.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    merged: dict[str, Any] = {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
        if isinstance(raw, dict):
            merged = {k: v for k, v in raw.items() if k not in data}
    except Exception:  # noqa: BLE001 — an unreadable file must not block saving settings
        merged = {}
    merged.update(data)
    content = yaml.safe_dump(merged, sort_keys=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        _atomic.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def save(payload: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any] | None:
    """Validate + apply ``payload`` and write the settings file.

    ``dry_run=True`` runs the SAME validation and writes nothing (returns None), so a caller that
    also saves another block can refuse the whole request before any part of it lands."""
    body = payload or {}
    if not isinstance(body, dict):
        raise ValueError("settings body must be an object")
    with _SETTINGS_LOCK:
        data = load()
        if "crew" in body:
            crew = body.get("crew")
            if crew is None:
                crew = {}
            if not isinstance(crew, dict):
                raise ValueError("crew must be an object")
            if "all_aboard_timeout_seconds" in crew:
                data["crew"]["all_aboard_timeout_seconds"] = _coerce_crew_timeout(
                    crew.get("all_aboard_timeout_seconds"))
            if "turn_timeout_seconds" in crew:
                data["crew"]["turn_timeout_seconds"] = _coerce_crew_turn_timeout(
                    crew.get("turn_timeout_seconds"))
        elif "crew_all_aboard_timeout_seconds" in body:
            data["crew"]["all_aboard_timeout_seconds"] = _coerce_crew_timeout(
                body.get("crew_all_aboard_timeout_seconds"))

        terminal = body.get("terminal_status")
        if terminal is not None:
            if not isinstance(terminal, dict):
                raise ValueError("terminal_status must be an object")
            if "finished_display_seconds" in terminal:
                data["terminal_status"]["finished_display_seconds"] = _coerce_finished(
                    terminal.get("finished_display_seconds"))
            if "long_idle_after_seconds" in terminal:
                data["terminal_status"]["long_idle_after_seconds"] = _coerce_long_idle(
                    terminal.get("long_idle_after_seconds"))
            if "thinking_timeout_seconds" in terminal:
                data["terminal_status"]["thinking_timeout_seconds"] = _coerce_thinking(
                    terminal.get("thinking_timeout_seconds"))

        pane_grid = body.get("pane_grid")
        if pane_grid is not None:
            if not isinstance(pane_grid, dict):
                raise ValueError("pane_grid must be an object")
            for name in PANE_GRID_RANGES:
                if name in pane_grid:
                    data["pane_grid"][name] = _coerce_pane_grid_int(
                        pane_grid.get(name), name)
            if "detached_render" in pane_grid:
                data["pane_grid"]["detached_render"] = _coerce_detached_render(
                    pane_grid.get("detached_render"))

        holy = body.get("holy_center")
        if holy is not None:
            if not isinstance(holy, dict):
                raise ValueError("holy_center must be an object")
            if "planning_enabled" in holy:
                data["holy_center"]["planning_enabled"] = bool(holy.get("planning_enabled"))
            if "crew_sending_enabled" in holy:
                data["holy_center"]["crew_sending_enabled"] = bool(holy.get("crew_sending_enabled"))

        suite = body.get("suite")
        if suite is not None:
            if not isinstance(suite, dict):
                raise ValueError("suite must be an object")
            if "start_voice" in suite:
                # strict: the JSON string "false" must never read as ON (bool("false") is True)
                if not isinstance(suite.get("start_voice"), bool):
                    raise ValueError("suite.start_voice must be true or false")
                data["suite"]["start_voice"] = suite["start_voice"]

        holo = body.get("holo")
        if holo is not None:
            if not isinstance(holo, dict):
                raise ValueError("holo must be an object")
            if "talk_mode" in holo:
                raise ValueError("holo.talk_mode was retired with the browser HologramChat "
                                 "(2026-10-30): /talk is always the desktop app's page")
            unknown = sorted(set(holo) - set(HOLO_VOICE_FIELDS) - {"updated_by"})
            if unknown:
                raise ValueError("unknown holo setting(s): " + ", ".join(unknown))
            by = holo.get("updated_by", "settings")
            if by not in HOLO_UPDATED_BY:
                raise ValueError("holo.updated_by must be one of " + ", ".join(HOLO_UPDATED_BY))
            # the native import runs BEFORE an operator write, so a legacy value can never
            # land later and look like it outranks this choice
            _migrate_native_locked(data)
            changed = False
            for name in HOLO_VOICE_FIELDS:
                if name in holo:
                    value = _coerce_holo_field(name, holo.get(name))
                    if value != data["holo"][name]:
                        changed = True
                    data["holo"][name] = value
                    data["holo"]["provenance"][name] = "operator"
            if changed:
                data["holo"]["revision"] = int(data["holo"].get("revision") or 0) + 1
                data["holo"]["updated_by"] = by

        chat = body.get("chat_history")
        if chat is not None:
            if not isinstance(chat, dict):
                raise ValueError("chat_history must be an object")
            if "transcript_source" in chat:
                src = chat.get("transcript_source")
                if src not in CHAT_TRANSCRIPT_SOURCES:
                    raise ValueError("chat_history.transcript_source must be one of "
                                     + ", ".join(CHAT_TRANSCRIPT_SOURCES))
                data["chat_history"]["transcript_source"] = src

        attachments = body.get("attachments")
        if attachments is not None:
            if not isinstance(attachments, dict):
                raise ValueError("attachments must be an object")
            if "sent_retention_days" in attachments:
                days = attachments.get("sent_retention_days")
                if (not isinstance(days, int) or isinstance(days, bool)
                        or days not in ATTACHMENT_RETENTION_DAYS):
                    raise ValueError("attachments.sent_retention_days must be one of "
                                     + ", ".join(str(d) for d in ATTACHMENT_RETENTION_DAYS))
                data["attachments"]["sent_retention_days"] = days

        wavefront = body.get("wavefront")
        if wavefront is not None:
            if not isinstance(wavefront, dict):
                raise ValueError("wavefront must be an object")
            if "workspace" in wavefront:
                data["wavefront"]["workspace"] = _contract_wavefront_workspace(
                    wavefront.get("workspace"))
            if "custom_commands" in wavefront:
                # STRICT on write: an empty name/line, bad token, dup, or over-limit raises (400) so the
                # operator gets a clear error instead of a silently-dropped row.
                data["wavefront"]["custom_commands"] = _coerce_custom_commands(
                    wavefront.get("custom_commands"))
            if "release_from_jail" in wavefront:
                data["wavefront"]["release_from_jail"] = bool(wavefront.get("release_from_jail"))
            if "exec_allowlist" in wavefront:
                # STRICT on write, same reasoning as custom_commands above.
                data["wavefront"]["exec_allowlist"] = _coerce_exec_allowlist(
                    wavefront.get("exec_allowlist"))
            if "exec_allowlist_released" in wavefront:
                data["wavefront"]["exec_allowlist_released"] = _coerce_exec_allowlist(
                    wavefront.get("exec_allowlist_released"))
            if "confine_exec_args" in wavefront:
                data["wavefront"]["confine_exec_args"] = bool(wavefront.get("confine_exec_args"))

        if dry_run:
            return None
        # gallery_settings and loop_engine are preserved from load() (already included in data).
        path = settings_path()
        _atomic_write(path, data)
    return snapshot()


class GalleryRevisionConflict(ValueError):
    """Expected Gallery settings revision does not match saved revision."""


def save_gallery_settings(bindings: dict[str, str], expected_revision: int) -> dict[str, Any]:
    """Atomically update terminal_bindings in gallery_settings.

    Validates target IDs and pane IDs syntactically. Callers are responsible
    for validating that target IDs exist in the manifest and pane IDs are live.

    The entire load → revision-check → write transaction is serialized by
    _SETTINGS_LOCK, so concurrent same-revision requests are guaranteed to
    produce exactly one success and one GalleryRevisionConflict rather than a
    silent overwrite.

    Returns the new gallery_settings dict (with bumped revision).
    Raises GalleryRevisionConflict if the saved revision != expected_revision.
    Raises ValueError for invalid IDs or duplicate pane IDs.
    """
    if not isinstance(bindings, dict):
        raise ValueError("bindings must be a mapping")
    # Validate IDs outside the lock — pure computation, no I/O.
    seen_panes: set[str] = set()
    clean: dict[str, str] = {}
    for target_id, pane_id in bindings.items():
        if not _valid_target_id(target_id):
            raise ValueError(f"invalid target_id: {target_id!r}")
        if not _valid_pane_id(pane_id):
            raise ValueError(f"invalid pane_id: {pane_id!r}")
        if pane_id in seen_panes:
            raise ValueError(f"duplicate pane_id: {pane_id!r}")
        seen_panes.add(pane_id)
        clean[target_id] = pane_id

    with _SETTINGS_LOCK:
        data = load()
        current_revision = data["gallery_settings"]["revision"]
        if current_revision != expected_revision:
            raise GalleryRevisionConflict(
                f"stale revision {expected_revision}; current gallery revision is {current_revision}")
        new_revision = current_revision + 1
        data["gallery_settings"]["terminal_bindings"] = clean
        data["gallery_settings"]["revision"] = new_revision
        path = settings_path()
        _atomic_write(path, data)

    return {"revision": new_revision, "terminal_bindings": clean}


def save_runtime_map(runtime_map: dict[str, str], expected_revision: int) -> dict[str, Any]:
    """Atomically update runtime_map in gallery_settings (serialized under _SETTINGS_LOCK).

    ``runtime_map`` maps bare command names to target IDs, e.g.
    ``{"grok": "codex", "opencode": "claude"}``.  Pass ``{}`` to clear all mappings.

    Raises GalleryRevisionConflict on stale revision.
    Raises ValueError for invalid runtime names or target IDs.
    """
    if not isinstance(runtime_map, dict):
        raise ValueError("runtime_map must be a mapping")
    clean: dict[str, str] = {}
    for runtime, target_id in runtime_map.items():
        if not _valid_target_id(runtime):
            raise ValueError(f"invalid runtime name: {runtime!r}")
        if not _valid_target_id(target_id):
            raise ValueError(f"invalid target_id: {target_id!r}")
        clean[runtime] = target_id

    with _SETTINGS_LOCK:
        data = load()
        current_revision = data["gallery_settings"]["revision"]
        if current_revision != expected_revision:
            raise GalleryRevisionConflict(
                f"stale revision {expected_revision}; current gallery revision is {current_revision}")
        new_revision = current_revision + 1
        data["gallery_settings"]["runtime_map"] = clean
        data["gallery_settings"]["revision"] = new_revision
        path = settings_path()
        _atomic_write(path, data)

    return {"revision": new_revision, "runtime_map": clean}


class LoopEngineRevisionConflict(ValueError):
    """Expected loop_engine settings revision does not match the saved revision."""


def save_loop_engine(block: dict[str, Any], expected_revision: int) -> dict[str, Any]:
    """Atomically update the loop_engine block (serialized under _SETTINGS_LOCK with a revision CAS).

    ``block`` is the full new loop_engine config (without revision); callers read the current block,
    apply their change (a settings save, or a single-pane keep-alive toggle), and pass the whole thing
    so a Settings save and a per-pane toggle can't silently clobber each other.

    Returns the new loop_engine dict (revision bumped).
    Raises LoopEngineRevisionConflict on a stale revision.
    """
    if not isinstance(block, dict):
        raise ValueError("loop_engine block must be a mapping")
    with _SETTINGS_LOCK:
        data = load()
        current_revision = data["loop_engine"]["revision"]
        if current_revision != expected_revision:
            raise LoopEngineRevisionConflict(
                f"stale revision {expected_revision}; current loop_engine revision is {current_revision}")
        merged = _normalize_loop_engine(block)
        merged["revision"] = current_revision + 1
        data["loop_engine"] = merged
        _atomic_write(settings_path(), data)
    return merged


def effective_loop_engine() -> dict[str, Any]:
    """The normalized loop_engine block (mirrors effective_terminal_status())."""
    return load()["loop_engine"]


# ── Agent spawn commands: validate / resolve / save ──────────────────────────────────

def _validate_spawn_command(kind: Any, name: Any, command: Any) -> str:
    """Validate one spawn-command override; return the cleaned command string.

    Refuses (raises ValueError — the API turns that into a 400 and NOTHING is written, so the
    old value survives): an unknown lane/agent, a non-string, an empty command, an shlex parse
    failure (an unclosed quote), or an empty argv[0]. argv[0] is deliberately NOT required to
    equal the CLI name — an operator may point at a wrapper script (the UI warns on that
    instead). CLI-specific flags are NEVER validated here: each CLI's flag set changes with
    versions, so no flag list is hardcoded — a wrong flag shows up as the pane dying with
    "exec failed", and the fix is the row's Reset button.
    """
    kind = str(kind or "").strip().lower()
    name = str(name or "").strip().lower()
    if kind not in SPAWN_COMMAND_KINDS:
        raise ValueError(
            f"kind must be one of {'|'.join(SPAWN_COMMAND_KINDS)}, got {kind!r}")
    if name not in SPAWN_COMMAND_AGENTS:
        raise ValueError(
            f"agent must be one of {', '.join(SPAWN_COMMAND_AGENTS)}, got {name!r}")
    if not isinstance(command, str):
        raise ValueError("command must be a string")
    cleaned = command.strip()
    if not cleaned:
        raise ValueError("command must not be empty")
    try:
        argv = shlex.split(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"command does not parse ({exc}) — check for an unclosed quote") from exc
    if not argv or not argv[0].strip():
        raise ValueError("command must start with the program to run (argv[0])")
    return cleaned


def _normalize_spawn_commands(raw: Any) -> dict[str, dict[str, str]]:
    """The saved ``spawn_commands`` block, cleaned: unknown lanes/agents, non-strings,
    unparsable entries, and empty lane dicts are dropped. Read-fail-safe: anything invalid
    simply falls back to the code default (only a SAVE is strict)."""
    out: dict[str, dict[str, str]] = {}
    if not isinstance(raw, dict):
        return out
    for kind in SPAWN_COMMAND_KINDS:
        lane = raw.get(kind)
        if not isinstance(lane, dict):
            continue
        cleaned: dict[str, str] = {}
        for name, command in lane.items():
            if str(name).strip().lower() not in SPAWN_COMMAND_AGENTS:
                continue
            try:
                cleaned[str(name).strip().lower()] = _validate_spawn_command(
                    kind, name, command)
            except ValueError:
                continue
        if cleaned:
            out[kind] = cleaned
    return out


def _spawn_command_tables() -> dict[str, dict[str, list]]:
    """The CODE-DEFAULT argv tables keyed by lane, from observatory/config.py.

    Imported lazily and fail-safe: operator_settings must stay importable without the
    observatory, and config.py lazily imports THIS module for the override read — neither
    may hold the other hostage at import time.
    """
    try:
        from observatory import config as _config
        return {
            "interactive": {k: list(v) for k, v in _config.AGENT_ARGV.items()},
            "autonomous": {k: list(v) for k, v in _config.CREW_RUNTIMES.items()},
        }
    except Exception:  # noqa: BLE001 — a settings read must never take down its caller
        return {"interactive": {}, "autonomous": {}}


def spawn_command_override_argv(kind: Any, name: Any) -> list[str]:
    """The operator's OVERRIDDEN argv for (lane, agent), shlex-parsed — [] when no override.

    Read AT SPAWN TIME by observatory/config.py's ``agent_argv`` / ``crew_runtime_argv``, so
    an override applies to the NEXT spawn with no restart. Fail-safe: any hiccup (unreadable
    YAML, a hand-edited invalid entry) reads as "no override" — the code default is always
    the fallback.
    """
    try:
        block = _normalize_spawn_commands(_load_raw().get("spawn_commands"))
        command = (block.get(str(kind or "").strip().lower()) or {}).get(
            str(name or "").strip().lower())
        return shlex.split(command) if command else []
    except Exception:  # noqa: BLE001 — never let a spawn break on a settings read
        return []


def spawn_argv(kind: Any, name: Any) -> list[str]:
    """The EFFECTIVE declared argv for (lane, agent): the operator override (shlex-parsed)
    or the code default from config.py's AGENT_ARGV / CREW_RUNTIMES — argv[0] UNRESOLVED
    (``resolve_agent_bin`` runs at the spawn seam, so an env ``<CLI>_BIN`` override still
    wins over both the settings override and the default). [] when neither knows the name.
    """
    override = spawn_command_override_argv(kind, name)
    if override:
        return override
    table = _spawn_command_tables().get(str(kind or "").strip().lower()) or {}
    return list(table.get(str(name or "").strip().lower()) or [])


def effective_spawn_commands() -> dict[str, Any]:
    """The Settings-section view: per lane, one row per editable agent with the EFFECTIVE
    command (override or default, shell-quoted), the code DEFAULT, whether it is overridden,
    and ``bin_differs`` — argv[0] differs from the default binary (a wrapper script is
    allowed, but the operator should SEE it)."""
    tables = _spawn_command_tables()
    block = _normalize_spawn_commands(_load_raw().get("spawn_commands"))
    out: dict[str, Any] = {}
    for kind in SPAWN_COMMAND_KINDS:
        defaults = tables.get(kind) or {}
        overrides = block.get(kind) or {}
        rows: dict[str, Any] = {}
        for name in SPAWN_COMMAND_AGENTS:
            default_argv = list(defaults.get(name) or [])
            default_cmd = shlex.join(default_argv) if default_argv else ""
            override_cmd = overrides.get(name)
            bin_differs = False
            if override_cmd:
                over_bin = os.path.basename(shlex.split(override_cmd)[0])
                default_bin = os.path.basename(default_argv[0]) if default_argv else ""
                bin_differs = bool(over_bin) and over_bin != default_bin
            rows[name] = {
                "effective": override_cmd or default_cmd,
                "default": default_cmd,
                "overridden": override_cmd is not None,
                "bin_differs": bin_differs,
            }
        out[kind] = rows
    return out


def save_spawn_command(kind: Any, name: Any, command: Any) -> dict[str, Any]:
    """Set ONE spawn-command override (validated FIRST — a bad command writes NOTHING, so
    the old value survives). Returns the effective spawn-commands view."""
    cleaned = _validate_spawn_command(kind, name, command)  # raises before any write
    kind = str(kind).strip().lower()
    name = str(name).strip().lower()
    with _SETTINGS_LOCK:
        data = load()
        block = dict(data.get("spawn_commands") or {})
        lane = dict(block.get(kind) or {})
        lane[name] = cleaned
        block[kind] = lane
        data["spawn_commands"] = block
        _atomic_write(settings_path(), data)
    return effective_spawn_commands()


def reset_spawn_command(kind: Any, name: Any) -> dict[str, Any]:
    """Remove ONE spawn-command override (back to the code default). The empty lane dict goes
    with it, so the YAML keeps ONLY genuine overrides. Returns the effective view."""
    kind = str(kind or "").strip().lower()
    name = str(name or "").strip().lower()
    if kind not in SPAWN_COMMAND_KINDS:
        raise ValueError(
            f"kind must be one of {'|'.join(SPAWN_COMMAND_KINDS)}, got {kind!r}")
    if name not in SPAWN_COMMAND_AGENTS:
        raise ValueError(
            f"agent must be one of {', '.join(SPAWN_COMMAND_AGENTS)}, got {name!r}")
    with _SETTINGS_LOCK:
        data = load()
        block = dict(data.get("spawn_commands") or {})
        lane = dict(block.get(kind) or {})
        lane.pop(name, None)
        if lane:
            block[kind] = lane
        else:
            block.pop(kind, None)
        data["spawn_commands"] = block
        _atomic_write(settings_path(), data)
    return effective_spawn_commands()


class SettingsFileCorrupt(RuntimeError):
    """The settings YAML exists but is not a readable mapping — a write was refused.

    Raised ONLY by :func:`update_raw_block`. The read paths stay fail-safe (a corrupt file
    reads as "no settings"); a WRITE is the one operation where guessing is destructive,
    because rewriting the file would replace the operator's whole document with just the
    block being saved.
    """


# ── Public seam for blocks this module's normalizer does not own ──────────────────────
# Other subsystems keep their own top-level block in the SAME YAML file (``crew_train`` —
# see conveyor_engine/settings.py). They used to reach into ``_SETTINGS_LOCK`` and
# ``_atomic_write`` directly; these two functions are the supported door, so the locking
# and the atomic-write shape stay owned here and private names can change freely.

def read_raw_block(name: str) -> dict[str, Any]:
    """The raw (un-normalized) top-level block ``name``, or ``{}``.

    Never raises: a missing file, unparseable YAML, a non-mapping document, or a
    non-mapping block all read as ``{}`` — callers of these unmanaged blocks are
    fail-safe-by-default (see the conveyor's "any hiccup ⇒ OFF" contract).
    """
    try:
        raw = _load_raw()
        block = raw.get(name) if isinstance(raw, dict) else None
    except Exception:  # noqa: BLE001 — a settings read must never take down its caller
        return {}
    return dict(block) if isinstance(block, dict) else {}


def update_raw_block(name: str, updates: dict[str, Any]) -> dict[str, Any]:
    """Merge ``updates`` into the raw top-level block ``name`` and persist the file.

    Only the named block's listed keys change; every other key — in that block or
    anywhere else in the document — round-trips untouched. Serialized under the same
    lock a normalized :func:`save` takes, so a raw write and a normalized save can
    never race, and written with the same atomic temp-file + ``os.replace``.

    Raises :class:`SettingsFileCorrupt` when the file EXISTS but does not parse as a
    mapping. The old behaviour was to start from an empty document, which silently
    replaced the operator's entire settings file (every other block included) with just
    this one block the moment a single stray character made the YAML unparseable.
    Refusing is recoverable — the file is left exactly as found and the caller reports
    the failure; a silent wipe is not.

    Returns the block as stored.
    """
    if not isinstance(updates, dict):
        raise ValueError("updates must be a mapping")
    with _SETTINGS_LOCK:
        path = settings_path()
        raw: dict[str, Any] = {}
        if path.exists():
            try:
                parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001 — surfaced as SettingsFileCorrupt
                raise SettingsFileCorrupt(
                    f"{path} is not valid YAML ({exc}); refusing to overwrite it") from exc
            if parsed is None:
                parsed = {}
            if not isinstance(parsed, dict):
                raise SettingsFileCorrupt(
                    f"{path} is not a YAML mapping (got {type(parsed).__name__}); "
                    "refusing to overwrite it")
            raw = parsed
        block = raw.get(name)
        block = dict(block) if isinstance(block, dict) else {}
        block.update(updates)
        raw[name] = block
        _atomic_write(path, raw)
    return dict(block)


def snapshot() -> dict[str, Any]:
    settings = load()
    effective = effective_timeout_seconds()
    turn = effective_crew_turn_timeout_seconds()
    terminal = effective_terminal_status()
    gallery = settings["gallery_settings"]
    env_overrides = {
        "crew_all_aboard": env_override_timeout_seconds() is not None,
        "crew_turn_timeout": os.environ.get("OBSERVATORY_CREW_TURN_TIMEOUT_S") not in (None, ""),
        "finished_display": os.environ.get("OBSERVATORY_FINISHED_DISPLAY_S") not in (None, ""),
        "long_idle": os.environ.get("OBSERVATORY_LONG_IDLE_S") not in (None, ""),
        "thinking_timeout": os.environ.get("OBSERVATORY_THINKING_TIMEOUT_S") not in (None, ""),
    }
    holy = effective_holy_center()
    return {
        "ok": True,
        "settings": settings,
        "effective": {
            "crew_all_aboard_timeout_seconds": effective,
            "crew_all_aboard_timeout_hours": effective / 3600,
            "crew_turn_timeout_seconds": turn,
            "crew_turn_timeout_hours": turn / 3600,
            **terminal,
            "long_idle_after_minutes": terminal["long_idle_after_seconds"] / 60,
        },
        "env_override": env_overrides["crew_all_aboard"],
        "env_overrides": env_overrides,
        "path": str(settings_path()),
        "gallery_settings": gallery,
        "holy_center": holy,
        "wavefront": effective_wavefront(),
        "spawn_commands": effective_spawn_commands(),
        "holo_voice": effective_holo_voice(),
    }

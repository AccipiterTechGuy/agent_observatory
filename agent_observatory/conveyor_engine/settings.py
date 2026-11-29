"""settings.py — the operator toggles the conveyor reads under the ``crew_train`` YAML block.

``crew_train.supervisor_merges`` — when **ON** the supervisor's briefing tells it to merge +
PUSH main as the terminal step, and the engine RECORDS the hash SU reports (the engine never
runs git itself — merge and push stay a SU responsibility, so they remain separable from the
loop). When **OFF** — the v1 default until T5 ships the Settings UI — the card ships
branch-ready and the human lands it (``merge_hash=""``).

``crew_train.autoclose_panes`` (T4b) — when **ON**, a run that reaches ✅ SHIPPED closes its
three role panes (CHECK-BEFORE-CLOSE: ownership against ``run.json`` + settled idle — see
:func:`conveyor_engine.panes.autoclose_shipped_panes`). Default **OFF**: today's panes stay
alive until the human closes them, exactly the docs/archive/CREW_TRAIN_PLAN.md rule ("not to close if
human want") — never destroy evidence silently before opt-in.

``crew_train.autoclose_delay_minutes`` — how long after ✅ SHIPPED that close happens. Default
**15 minutes**, because an INSTANT close races the supervisor's own terminal step: with
merge_on_pass/push_on_merge ON the SU pane is still running ``git merge``/``git push`` when the
run reaches SHIPPED, and killing its pane mid-push loses the landing. The delay and
``coder_switch_after`` are the numeric keys in this block — :func:`_read_crew_train_int` clamps the delay to [0, 1440] and degrades any
garbage to the default (an unreadable value must never resolve to "close instantly").

``crew_train.autofeed`` (T3) — when **ON**, the observatory's OWN conveyor loop (started in
``app.py``'s lifespan, see :mod:`conveyor_engine.autofeed`) notices 🚉 ON RAILS cards and
departs them itself, one at a time — no human running ``--live`` by hand. Default **OFF**
(the proven arming philosophy: nothing surprise-departs until the operator flips the
Settings checkbox). :func:`set_autofeed_enabled` is the Settings SAVE path.

``crew_train.merge_on_pass`` / ``crew_train.push_on_merge`` (T5) — the split of the old combined
``supervisor_merges`` flag into two Settings-page switches so the operator picks a trust level:
Merge (SU merges the PASSed branch into main LOCALLY) and Push (SU also pushes — gated behind
Merge, since pushing a merge that never happened is meaningless). :func:`push_effective` is the
AND of both — the only thing the loop/briefing need to decide whether to actually push. The old
``supervisor_merges`` key is NOT removed: if the new keys are absent from the YAML, a legacy
``supervisor_merges: true`` is read as merge_on_pass=ON + push_on_merge=ON (the old combined
behaviour), so an operator's existing setting keeps working unchanged after this upgrade.

READ-ONLY + public-API-only for the TWO T2/T4b toggles: both read the operator settings YAML
through ``operator_settings.store.read_raw_block()`` (never a private accessor, never a write).
Neither key is in the normalizer until T5, so we read the RAW block (un-normalized) and
default to OFF.
Each has its own env door for ops/tests (mirrors the ``HOLY_CENTER_ARM_LAUNCH`` floor pattern).
Any hiccup ⇒ OFF (fail-safe: never auto-push, never auto-close, never auto-feed on ambiguity).

``autofeed`` additionally ships a WRITER (:func:`set_autofeed_enabled`) — the Settings page
needs to persist the checkbox somewhere, and T5's normalizer doesn't know this key yet. The
writer merges ONLY ``crew_train.autofeed`` into the raw YAML (every other key, in that block
or elsewhere in the file, round-trips untouched) via the PUBLIC seam
``operator_settings.store.update_raw_block()``, which serializes it under the SAME lock a
normal settings save uses, so a concurrent normalized save can never race this raw one.

WRITE-SIDE FAIL-LOUD (B3): if the settings YAML exists but does not parse as a mapping, a
save RAISES ``operator_settings.store.SettingsFileCorrupt`` and leaves the file untouched.
It used to start from an empty document — which silently replaced the operator's WHOLE
settings file with just the ``crew_train`` block the moment one stray character broke the
YAML. Reads stay fail-safe (corrupt ⇒ OFF); only the destructive direction refuses.
"""
from __future__ import annotations

import os

#: The operator-settings key (T5 wires the Settings UI + normalizer; until then it lives only
#: in the raw YAML and defaults OFF here).
SETTINGS_KEY = "crew_train.supervisor_merges"
#: Env override door (ops/tests): 1/true/yes/on ⇒ ON, anything else ⇒ OFF.
ENV_OVERRIDE = "OBSERVATORY_TRAIN_SUPERVISOR_MERGES"

#: T4b's toggle — same YAML block, same shape, same fail-safe-OFF contract.
SETTINGS_KEY_AUTOCLOSE = "crew_train.autoclose_panes"
ENV_OVERRIDE_AUTOCLOSE = "OBSERVATORY_TRAIN_AUTOCLOSE_PANES"

#: The autoclose DELAY (minutes after SHIPPED) — the only NUMERIC key in the block. It exists
#: because an instant close races the supervisor's own merge+push: with merge_on_pass /
#: push_on_merge ON the SU pane may still be running ``git merge``/``git push`` when the sweep
#: fires. Default 15 min, clamped to [0, 1440]; garbage ⇒ the default (fail-safe: an
#: unreadable value must never mean "close instantly").
SETTINGS_KEY_AUTOCLOSE_DELAY = "crew_train.autoclose_delay_minutes"
ENV_OVERRIDE_AUTOCLOSE_DELAY = "OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN"
AUTOCLOSE_DELAY_DEFAULT_MIN = 15
AUTOCLOSE_DELAY_MIN_MIN = 0
AUTOCLOSE_DELAY_MAX_MIN = 1440          # 24h — the ceiling a typo can't blow past

#: A card with a second coder (CO2) moves to it by itself when a gate would send the work back to
#: the coder more than this many times: at 2, the third time back goes to CO2. Clamped to [1, 5];
#: garbage ⇒ the default. Read at each coder step, so a Settings change applies to running trains.
#: A card's own ``coder_switch_after`` (train_store, same range) wins over this one.
SETTINGS_KEY_CODER_SWITCH_AFTER = "crew_train.coder_switch_after"
ENV_OVERRIDE_CODER_SWITCH_AFTER = "OBSERVATORY_TRAIN_CODER_SWITCH_AFTER"
CODER_SWITCH_AFTER_DEFAULT = 2
CODER_SWITCH_AFTER_MIN = 1
CODER_SWITCH_AFTER_MAX = 5

#: T3's toggle — the observatory's own conveyor loop departs 🚉 ON RAILS cards by itself.
SETTINGS_KEY_AUTOFEED = "crew_train.autofeed"
ENV_OVERRIDE_AUTOFEED = "OBSERVATORY_TRAIN_AUTOFEED"

#: T5's split of the old combined toggle — Merge (SU merges locally) and Push (SU also pushes,
#: inert unless Merge is ON). Both default OFF; both alias the legacy ``supervisor_merges`` key
#: when unset (see module doc header).
SETTINGS_KEY_MERGE_ON_PASS = "crew_train.merge_on_pass"
ENV_OVERRIDE_MERGE_ON_PASS = "OBSERVATORY_TRAIN_MERGE_ON_PASS"
SETTINGS_KEY_PUSH_ON_MERGE = "crew_train.push_on_merge"
ENV_OVERRIDE_PUSH_ON_MERGE = "OBSERVATORY_TRAIN_PUSH_ON_MERGE"
_LEGACY_KEY = "supervisor_merges"

_TRUEISH = {"1", "true", "yes", "on"}

#: The top-level block this module owns inside the operator settings YAML. The normalizer
#: in :mod:`operator_settings.store` does not know these keys (until T5), so they are read
#: and written through that module's PUBLIC raw-block seam — never a private accessor.
_BLOCK = "crew_train"


def _crew_train_block() -> dict:
    """The raw ``crew_train`` block from the operator settings YAML (``{}`` if absent).

    Public-API-only: :func:`operator_settings.store.read_raw_block` owns the file access
    and is itself never-raising, so every hiccup lands on this module's fail-safe default.
    """
    from operator_settings import store as _settings
    return _settings.read_raw_block(_BLOCK)


def _read_crew_train_bool(key: str, env_override: str, *, legacy_key: str | None = None) -> bool:
    """Shared reader for a boolean flag under the ``crew_train`` YAML block.

    Precedence: env override > operator settings YAML (``crew_train.<key>``) > (if ``legacy_key``
    is given and ``key`` is absent) the legacy key's value > OFF. Never raises — a missing/corrupt
    settings file or a missing ``operator_settings`` module is treated as OFF (fail-safe: ambiguity
    never turns a destructive toggle on)."""
    env = os.environ.get(env_override)
    if env is not None:
        return env.strip().lower() in _TRUEISH
    try:
        block = _crew_train_block()
        if key in block:
            return bool(block.get(key))
        if legacy_key is not None:
            return bool(block.get(legacy_key, False))
        return False
    except Exception:  # noqa: BLE001 — any failure ⇒ OFF (never auto-push on a read error)
        return False


def supervisor_merges_enabled() -> bool:
    """Deprecated combined flag (kept for back-compat/migration — see
    :func:`merge_on_pass_enabled` / :func:`push_effective` for the T5 split). Default OFF."""
    return _read_crew_train_bool("supervisor_merges", ENV_OVERRIDE)


def merge_on_pass_enabled() -> bool:
    """True iff the SU merges the PASSed branch into main LOCALLY after this run. Default
    OFF. Falls back to the legacy ``supervisor_merges`` value when the new key is unset."""
    return _read_crew_train_bool("merge_on_pass", ENV_OVERRIDE_MERGE_ON_PASS,
                                  legacy_key=_LEGACY_KEY)


def push_on_merge_enabled() -> bool:
    """True iff the SU also pushes ``origin main`` after merging. Default OFF. Falls back
    to the legacy ``supervisor_merges`` value when the new key is unset (so an old ON setting
    keeps pushing, matching its pre-T5 behaviour)."""
    return _read_crew_train_bool("push_on_merge", ENV_OVERRIDE_PUSH_ON_MERGE,
                                  legacy_key=_LEGACY_KEY)


def push_effective() -> bool:
    """True iff a push should actually happen this run — Push is inert unless Merge is ON."""
    return merge_on_pass_enabled() and push_on_merge_enabled()


def _clamp_int(value, *, default: int, lo: int, hi: int) -> int:
    """Coerce ``value`` to an int in ``[lo, hi]``; anything un-coercible ⇒ ``default``.

    Garbage (``""``, ``None``, ``"soon"``, a list, NaN) is NOT a reason to close panes early —
    it falls back to the default, then clamps. ``True``/``False`` are rejected too (a bool where
    a number belongs is a mis-set key, not a 1/0)."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        n = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, n))


def _read_crew_train_int(key: str, env_override: str, *, default: int, lo: int, hi: int) -> int:
    """Shared reader for a NUMERIC key under the ``crew_train`` YAML block.

    Same precedence as :func:`_read_crew_train_bool` (env > YAML > default) and the same
    never-raises contract; the value is clamped to ``[lo, hi]`` and any unreadable/garbage
    value degrades to ``default`` (fail-safe — see :data:`SETTINGS_KEY_AUTOCLOSE_DELAY`)."""
    env = os.environ.get(env_override)
    if env is not None:
        return _clamp_int(env.strip(), default=default, lo=lo, hi=hi)
    try:
        block = _crew_train_block()
        if key not in block:
            return default
        return _clamp_int(block.get(key), default=default, lo=lo, hi=hi)
    except Exception:  # noqa: BLE001 — any failure ⇒ the default delay (never an instant close)
        return default


def _set_crew_train_value(key: str, value):
    """Shared writer for ONE key under the ``crew_train`` YAML block — merges ONLY
    ``crew_train.<key>`` into the raw YAML (every other key round-trips untouched), under the
    same lock a normalized settings save uses.

    Goes through :func:`operator_settings.store.update_raw_block`, the public seam, rather
    than that module's private lock/atomic-writer. A CORRUPT settings file now RAISES
    (``SettingsFileCorrupt``) instead of starting from an empty document: the old behaviour
    replaced the operator's entire settings file with just this one block whenever the YAML
    failed to parse. An explicit Settings click deserves a loud failure with the file intact."""
    from operator_settings import store as _op_settings

    _op_settings.update_raw_block(_BLOCK, {key: value})
    return value


def _set_crew_train_bool(key: str, enabled: bool) -> bool:
    """Persist a boolean flag under the ``crew_train`` YAML block."""
    return bool(_set_crew_train_value(key, bool(enabled)))


def set_merge_on_pass_enabled(enabled: bool) -> bool:
    """Persist ``crew_train.merge_on_pass`` — the Settings SAVE path for the Merge toggle."""
    return _set_crew_train_bool("merge_on_pass", enabled)


def set_push_on_merge_enabled(enabled: bool) -> bool:
    """Persist ``crew_train.push_on_merge`` — the Settings SAVE path for the Push toggle."""
    return _set_crew_train_bool("push_on_merge", enabled)


def merge_summary_line(merge_on: bool, push_on: bool, branch: str = "master") -> str:
    """A one-line SU-facing summary of the resolved merge/push state for THIS run.

    Kept substring-compatible with the legacy ``toggle_state_line`` wording (``merge toggle =
    ON``/``= OFF``) so callers can still detect the coarse state, while spelling out the push
    arm distinctly (push is meaningless — and never mentioned as an action — while merge is
    OFF). ``branch`` is the run's LANDING branch (:func:`briefings.landing_branch`); it used to
    be a literal ``main`` here while the action lines said ``master`` (2026-10-06)."""
    if not merge_on:
        return ("merge toggle = OFF — ship BRANCH-READY (leave merge_hash empty); the human "
                "lands the branch. (Push is inert while Merge is OFF.)")
    if not push_on:
        return ("merge toggle = ON, push = OFF — after PASS, `git merge --no-ff` the branch "
                f"into {branch} LOCALLY; do NOT push — the human publishes. Put the merge commit "
                "hash in your verdict (`merge: <hash>`).")
    return (f"merge toggle = ON, push = ON — after PASS, `git merge --no-ff` into {branch} AND "
            f"`git push origin {branch}`; put the pushed hash in your verdict "
            "(`merge: pushed <hash>`).")


def autoclose_panes_enabled() -> bool:
    """True iff a SHIPPED run may auto-close its three panes. Default OFF (T4b)."""
    return _read_crew_train_bool("autoclose_panes", ENV_OVERRIDE_AUTOCLOSE)


def set_autoclose_panes_enabled(enabled: bool) -> bool:
    """Persist ``crew_train.autoclose_panes`` — the Settings SAVE path for the T4b toggle."""
    return _set_crew_train_bool("autoclose_panes", enabled)


def autoclose_delay_minutes() -> int:
    """Minutes a SHIPPED run's panes stay open before the sweep closes them. Default 15.

    Read PER TICK by the sweep (:func:`conveyor_engine.panes.sweep_shipped_panes`), so a
    Settings change applies to runs that already shipped — no restart, no re-departure."""
    return _read_crew_train_int("autoclose_delay_minutes", ENV_OVERRIDE_AUTOCLOSE_DELAY,
                                default=AUTOCLOSE_DELAY_DEFAULT_MIN,
                                lo=AUTOCLOSE_DELAY_MIN_MIN, hi=AUTOCLOSE_DELAY_MAX_MIN)


def set_autoclose_delay_minutes(minutes) -> int:
    """Persist ``crew_train.autoclose_delay_minutes`` (clamped) — the Settings SAVE path.

    The CLAMPED value is what gets written, so the YAML can never hold a delay the reader
    would have to correct on every read. Returns the value actually stored."""
    value = _clamp_int(minutes, default=AUTOCLOSE_DELAY_DEFAULT_MIN,
                       lo=AUTOCLOSE_DELAY_MIN_MIN, hi=AUTOCLOSE_DELAY_MAX_MIN)
    return int(_set_crew_train_value("autoclose_delay_minutes", value))


def coder_switch_after() -> int:
    """Times a gate may send the work back to coder 1 before a card with a CO2 moves to it."""
    return _read_crew_train_int("coder_switch_after", ENV_OVERRIDE_CODER_SWITCH_AFTER,
                                default=CODER_SWITCH_AFTER_DEFAULT,
                                lo=CODER_SWITCH_AFTER_MIN, hi=CODER_SWITCH_AFTER_MAX)


def set_coder_switch_after(rounds) -> int:
    """Persist ``crew_train.coder_switch_after`` (clamped) — the Settings SAVE path."""
    value = _clamp_int(rounds, default=CODER_SWITCH_AFTER_DEFAULT,
                       lo=CODER_SWITCH_AFTER_MIN, hi=CODER_SWITCH_AFTER_MAX)
    return int(_set_crew_train_value("coder_switch_after", value))


def autofeed_enabled() -> bool:
    """True iff the observatory's own conveyor loop may depart ON RAILS cards by itself.

    Default OFF (T3's arming philosophy) — read PER TICK by :mod:`conveyor_engine.autofeed`
    so flipping the Settings checkbox needs no restart."""
    return _read_crew_train_bool("autofeed", ENV_OVERRIDE_AUTOFEED)


def set_autofeed_enabled(enabled: bool) -> bool:
    """Persist ``crew_train.autofeed`` to the raw settings YAML — the Settings SAVE path.

    Bypasses the operator_settings normalizer on purpose (mirrors the read side: this key
    isn't normalizer-known until T5) but goes through that module's PUBLIC raw-block seam,
    so it still takes the same file lock + atomic write as a normalized save and cannot
    race one. A WRITE failure (disk full, permissions, or a corrupt settings file) raises —
    the operator's explicit Settings click deserves a loud error, not silent failure to
    persist their toggle."""
    return _set_crew_train_bool("autofeed", enabled)


def toggle_state_line(enabled: bool) -> str:
    """A one-line human summary of the merge toggle for a briefing / dry-run plan."""
    if enabled:
        return ("merge toggle = ON — the SUPERVISOR verifies, then merges + PUSHES main and "
                "reports the hash; the engine records it.")
    return ("merge toggle = OFF — ship BRANCH-READY (do NOT push); the human lands the branch. "
            "(v1 default until T5 ships the Settings toggle.)")

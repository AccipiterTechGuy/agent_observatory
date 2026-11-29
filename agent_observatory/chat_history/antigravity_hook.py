"""The antigravity SessionStart hook channel — install, canary, and the per-pane ledger.

WHY THIS EXISTS (the 2026-08-15 card, binding prescription (b)). The card's binding probe asked
first whether the pane's agy holds transcript_full.jsonl or its brain dir open — measured live:
it holds NEITHER (the presence lock it holds instead, `presence/<conversationId>.lock`, is
corroboration, not the probed shape). So the binding channel is the one the 2026-08-11 research
(`Research_from_Crew/secure-antigravity-…/per_cli/antigravity.md`, §4) and the 2026-08-12 smoke
test (`docs/reference/ANTIGRAVITY_HOOKS_SMOKE_TEST.md`) proved: a SessionStart-class hook whose
payload carries `conversationId` + `transcriptPath` VERBATIM, re-verified live on this box for
this rework (agy 1.1.13 TUI, real HOME — payload captured in
`.train-scratch/2026-08-15_0005-agy-probe/hookcheck/`).

THREE MOVING PARTS, ONE MODULE, because the shape-trap defence only works when all three agree:

  1. INSTALL — `ensure_hook_installed` merges ONE named hook into `~/.gemini/config/hooks.json`
     (the global discovery root the smoke test proved; `.agents/` is never read). MERGE, never
     clobber: an existing file keeps every other entry byte-for-byte; an UNPARSEABLE existing
     file is left untouched and reported (the canary then fails visibly — the operator's config
     is never destroyed to make our lane work). The handler is `bin/agy_sessionstart_hook.sh`
     from THIS repo, run via `sh -c` by agy; with no `AGY_HOOK_LEDGER` in its environment it is
     a perfect no-op, so the operator's own non-suite agy runs are never recorded.
  2. THE CANARY — `run_canary` is the shape-trap defence the card demands: a malformed hook
     config loads with exit 0 and ZERO hooks, silently. The only positive control is agy's own
     free, zero-quota probe (`agy -p "/hooks" --output-format json` — `num_turns: 0`,
     `total_tokens: 0`, ~5 s, verified live on 1.1.13): the named hook must be listed, from OUR
     config path, with a SessionStart action on OUR handler. If the probe cannot prove that, the
     binding must not happen — the pane falls back to screen, VISIBLY.
  3. THE LEDGER — at spawn the provider plan sets `AGY_HOOK_LEDGER=<abs path>` in the pane's
     environment (the name avoids the OBSERVATORY_/PTYD_/VTT_/STT_ prefixes both scrub layers
     strip), the handler appends `"<epoch>\\t<payload json>"` per conversation. `read_ledger`
     parses it FAIL-CLOSED: a malformed line is a shape change, not a row.

NOT a vendor_*.py module — the vendor family is AST-frozen read-only
(`tests/test_vendor_is_binding_only`); this module writes one config file and runs one probe,
so it lives outside that namespace beside `provider_session_registry`.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess

from common import atomic as _atomic

from . import store as _store

log = logging.getLogger(__name__)

#: The named hook, as listed by `agy -p "/hooks"`. Top-level keys in hooks.json are hook NAMES
#: (the named-wrapper shape — a wrong shape loads ZERO hooks with exit 0, the trap the canary
#: exists to catch).
HOOK_NAME = "observatory-antigravity-binding"

#: The pane environment variable that names the per-pane ledger file. Plain agy runs never
#: carry it, and the handler no-ops then — the operator's own conversations are never recorded.
#: The name deliberately avoids the OBSERVATORY_/PTYD_/VTT_/STT_ prefixes: BOTH scrub layers
#: (`observatory.config.is_pane_scrubbed_env_key` and ptyd's own `scrub_service_env`) strip
#: those from every spawned pane.
LEDGER_ENV_VAR = "AGY_HOOK_LEDGER"

#: Subdirectory of the chat_history store holding the per-pane hook ledgers. One NDJSON file
#: per pane: "<epoch>\t<SessionStart payload json>".
_LEDGER_DIR = "_agy_hook_ledger"

#: The probe's own bounds: the documented free surface takes ~5 s on this box; 30 s is a hung
#: binary, not a slow probe.
_CANARY_TIMEOUT_S = 30.0


def handler_path() -> str:
    """The absolute path of THIS repo's SessionStart handler script."""
    return os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                         os.pardir, "bin", "agy_sessionstart_hook.sh"))


def hook_config_path() -> str:
    """The global hook config agy actually reads (the smoke test's §3: NOT `~/.agents/`)."""
    return os.path.expanduser("~/.gemini/config/hooks.json")


def ledger_path_for(token: str):
    """The per-pane ledger file for one hook token — a path inside the chat_history store."""
    safe_token = "".join(c for c in str(token or "") if c.isalnum() or c in "-_")
    return _store._safe(_LEDGER_DIR, f"{safe_token}.ndjson")


def _hook_entry() -> dict:
    return {"enabled": True,
            "SessionStart": [{"type": "command",
                              "command": handler_path(), "timeout": 10}]}


def ensure_hook_installed() -> str:
    """Merge our named hook into the global config; ``""`` on success, else the diagnostic.

    IDEMPOTENT and MERGE-ONLY: an existing config keeps every other entry; an entry of ours
    that already names this repo's handler is left byte-identical (no write at all, so the
    common path is a read). An UNPARSEABLE existing file is never overwritten — reported, and
    the canary fails visibly instead. Never raises: a defect here reads as "not installed",
    which the canary turns into a visible fallback at discovery time.
    """
    try:
        path = hook_config_path()
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = handle.read()
        except OSError:
            raw = ""
        data = {}
        if raw.strip():
            try:
                data = json.loads(raw)
            except ValueError:
                return "hook_config_unparseable"
            if not isinstance(data, dict):
                return "hook_config_not_an_object"
        want = _hook_entry()
        current = data.get(HOOK_NAME)
        if current == want:
            return ""
        data[HOOK_NAME] = want
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + f".tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(tmp, 0o600)
        _atomic.replace(tmp, path)
        log.info("antigravity binding hook installed into %s", path)
        return ""
    except Exception:  # noqa: BLE001 — a hook-install defect must never break a spawn
        log.exception("antigravity ensure_hook_installed failed")
        return "hook_install_error"


def run_canary(timeout_s: float = _CANARY_TIMEOUT_S) -> tuple:
    """``(ok, detail)`` — the shape-trap defence, through agy's own free probe.

    `agy -p "/hooks" --output-format json` answers without a model turn (zero quota, measured
    on 1.1.13: `num_turns: 0`, `total_tokens: 0`) and lists the hooks agy ACTUALLY loaded, with
    their source config and actions. OK only when OUR named hook is listed, enabled, sourced
    from OUR config path, and carrying a SessionStart action on OUR handler — the exact set a
    malformed-config/zero-hooks silent failure cannot fake.
    """
    import shutil
    binary = shutil.which("agy") or "agy"
    try:
        proc = subprocess.run(
            [binary, "-p", "/hooks", "--output-format", "json"],
            capture_output=True, text=True, timeout=timeout_s, check=False, encoding="utf-8")
    except subprocess.TimeoutExpired:
        return False, "canary_probe_timeout"
    except OSError as exc:
        return False, f"canary_probe_unrunnable:{exc.__class__.__name__}"
    if proc.returncode != 0:
        return False, f"canary_probe_exit:{proc.returncode}"
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return False, "canary_probe_unparseable"
    hooks = (((payload or {}).get("command") or {}).get("data") or {}).get("hooks")
    if not isinstance(hooks, list):
        return False, "canary_probe_no_hooks_list"
    config_path = os.path.realpath(hook_config_path())
    handler = os.path.realpath(handler_path())
    for hook in hooks:
        if not isinstance(hook, dict) or hook.get("name") != HOOK_NAME:
            continue
        if hook.get("enabled") is False:
            return False, "canary_hook_disabled"
        source = hook.get("source")
        if isinstance(source, str) and source and \
                os.path.realpath(os.path.expanduser(source)) != config_path:
            return False, f"canary_hook_wrong_source:{source}"
        for action in hook.get("actions") or []:
            if not isinstance(action, dict) or action.get("event") != "SessionStart":
                continue
            command = str(action.get("command") or "")
            if handler in command or os.path.basename(handler) in command:
                return True, "canary_ok"
        return False, "canary_hook_no_sessionstart_action"
    return False, "canary_hook_not_loaded"


def read_ledger(path) -> tuple:
    """``(payloads, diagnostic)`` — the pane's hook ledger, FAIL-CLOSED.

    Rows are `"<epoch>\\t<payload json>"` as the handler appends them. A line that does not
    parse is a COMPLETE record this build cannot read — the same door as the JSONL reader's
    malformed-line rule, one channel over. ``OSError`` (absent file) reads as "no rows yet" —
    the bind window owns that clock.
    """
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                stamp, _, body = line.partition("\t")
                try:
                    payload = json.loads(body)
                except ValueError:
                    payload = None
                if not isinstance(payload, dict):
                    return rows, f"hook_ledger_malformed:{number}"
                rows.append(payload)
    except OSError:
        return [], ""
    return rows, ""

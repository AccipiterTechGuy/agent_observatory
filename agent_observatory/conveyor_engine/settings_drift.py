"""settings_drift.py — the SETTINGS-DRIFT ALARM: a CLI's own user settings changed while the train
booted or set up a pane, and the train's own setup does not explain it.

WHY (train run 2026-11-12_0001). A setup line's Enter landed in claude's fullscreen-renderer upsell,
picked "Yes, try it", and claude wrote ``"tui": "fullscreen"`` into the operator's GLOBAL
``~/.claude/settings.json`` — every claude session on the machine changed. Nothing in the run log
said so. The pop-up guard (:mod:`common.popups`) stops that write from happening; this module makes
sure that if ANY write like it ever happens again — a pop-up nobody foresaw, a CLI that persists
more than it says — the run log and the board say so, loudly, naming the key.

READ-ONLY, ALWAYS. The settings files are opened for reading and fingerprinted; nothing here writes
them, and a drift is never "fixed" — it is reported. Restoring a value is the operator's decision.

PRIVACY. Key NAMES are always reported. A VALUE is shown only for keys on :data:`PLAIN_KEYS` (plain,
non-secret preferences like ``tui``/``theme``/``model``), and never for a key whose path looks
secret (:data:`SECRET_RE` — env, token, key, secret, auth, apiKeyHelper, credentials, …). Every
other value is compared by digest only and printed as "value hidden".
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

# ----------------------------------------------------------------------------- sources
#: Each runtime's OWN user settings files: ``(path, format, filter)`` — one entry for EVERY runtime
#: in ``train/agent_config.json``. ``filter`` names a key filter for files that mix preferences with
#: CLI bookkeeping (``~/.claude.json``). A missing file is an empty fingerprint; a file that appears
#: during boot reports its keys as added. Where the suite already reads a file, that is the path
#: used (hermes: ``calibration/hermes_local.py`` / ``observatory/hermes_pane_tag.py``; grok and
#: opencode: ``observatory/config.py``; qwen: ``calibration``). kimi's and antigravity's are the
#: CLIs' documented config homes, not yet seen on a machine running this suite.
SOURCES: dict = {
    "claude": (("~/.claude/settings.json", "json", ""), ("~/.claude.json", "json", "claude_state")),
    "codex": (("~/.codex/config.toml", "toml", ""),),
    "hermes": (("~/.hermes/config.yaml", "yaml", ""),),          # $HERMES_HOME/config.yaml wins
    "kimi": (("~/.kimi/config.toml", "toml", ""), ("~/.kimi/config.json", "json", "")),
    "qwen": (("~/.qwen/settings.json", "json", ""),),
    "antigravity": (("~/.gemini/settings.json", "json", ""),
                    ("~/.gemini/antigravity-cli/settings.json", "json", "")),
    "opencode": (("~/.config/opencode/opencode.json", "json", ""),),
    "grok": (("~/.grok/config.toml", "toml", ""),),
}

#: Keys the TRAIN'S OWN setup writes, per runtime — expected, never drift. EXACT key paths only
#: (audit, rework #1: matching any key NAMED like "model" exempted ``env.modelApiKey``). ``<model>``
#: is one key segment; ``<cwd>`` is the pane's own working directory (a trust answer records it).
#:   claude: ``/model`` → ``model``; ``/effort`` → ``effortLevel`` (2.1.x also files it per model
#:           under ``modelSettings.<model>.effortLevel`` — measured on this card)
#:   codex : the ``/model`` picker saves ``model`` + ``model_reasoning_effort``; answering the trust
#:           menu appends ``projects."<cwd>".trust_level``
#:   hermes: its picker's choice is ``model.default`` on ``model.provider``
#:   antigravity (1.5.11, measured 2026-11-18): the ``/model`` pick AND ``/effort <level>`` both
#:           save ``model`` in ``~/.gemini/antigravity-cli/settings.json`` as one string,
#:           ``"Gemini 4 Hydrogen (High)"`` — model and effort together
#: A runtime with NO entry has nothing exempted: its model switch, if it persists one, is reported
#: as drift until someone measures the key and lists it here (loud by design, never silent).
EXPECTED: dict = {
    "claude": ("model", "effortLevel", "modelSettings.<model>.effortLevel"),
    "codex": ("model", "model_reasoning_effort", 'projects."<cwd>".trust_level'),
    "hermes": ("model.default", "model.provider"),
    "antigravity": ("model",),
}

#: TRUST LISTS — a key holding a LIST of folder paths that the CLI APPENDS the pane's working
#: directory to when the train answers its "do you trust this folder?" question. Expected only when
#: the list grew by the pane's own folder(s) and lost nothing; any other change to the key (an entry
#: removed, a folder that is not this pane's) is still drift. antigravity 1.5.11 keeps one such list
#: (measured 2026-11-18: every fresh worktree's departure added it, and the board raised "Departure
#: needs calibration" for the train's own trust answer).
TRUST_LISTS: dict = {
    "antigravity": ("trustedWorkspaces",),
}

#: CLI BOOKKEEPING that changes on every boot by design — not settings, never reported.
VOLATILE: dict = {
    "codex": (r"tui\.model_availability_nux\..+",),
}
#: ``~/.claude.json`` is mostly state (counters, caches, timestamps, per-project records); its
#: SETTINGS are what is left after this filter (e.g. ``autoUpdates``, ``theme``, ``editorMode``).
#: ``fullscreenBootPending.<pid>.*`` and ``fullscreenBootStrikes.*`` (seen live on this card, claude
#: 2.1.322 in fullscreen mode): a per-process boot record claude writes at start, and the count of
#: fullscreen boots that did not finish cleanly (a force-closed pane leaves its record behind and
#: the next boot counts a strike) — bookkeeping, like the counters (``*Pending`` / ``*Strikes``).
#: ``fullscreenAutoDisabled.{at,strikes,version}`` (run 2026-11-18_0007, departure pre-flight): the
#: record claude writes when it turns fullscreen off by itself after those strikes — its own
#: decision log, not a setting (the ``tui`` setting stays watched).
_CLAUDE_STATE_RE = re.compile(
    r"^(projects|numStartups|userID|machineID|oauthAccount|installMethod|firstStart\w*|"
    r"tipsHistory\w*|seenNotifications|githubRepoPaths|replBridgePlaceholders|pluginUsage|"
    r"skillUsage|migrationVersion|has[A-Z]\w*|cached\w*|\w*Cache|\w*CacheSlots|\w*Count|"
    r"\w*Counts|\w*At|\w*Date|\w*Time|\w*LastFetched|\w*LastChecked|\w*Seen|\w*SeenAt|"
    r"\w*Version|\w*Impressions|\w*Migration\w*|\w*Noticed|\w*Notice|\w*Attempted|"
    r"\w*Installed|\w*EverConnected|\w*Remaining|\w*Status\w*|\w*Roster|\w*SurfacesSeen|"
    r"\w*Pending|\w*Strikes|fullscreenAutoDisabled)(\.|$)")

#: Values that may be printed — plain, non-secret preferences (matched on the key's LAST segment).
PLAIN_KEYS = frozenset({
    "tui", "theme", "model", "effortLevel", "editorMode", "verbose", "autoUpdates", "outputStyle",
    "includeCoAuthoredBy", "alwaysThinkingEnabled", "cleanupPeriodDays", "preferredNotifChannel",
    "autoCompactEnabled", "diffTool", "skipDangerousModePermissionPrompt", "agentPushNotifEnabled",
    "model_reasoning_effort", "approval_policy", "sandbox_mode", "check_for_update_on_startup",
    "trust_level", "defaultMode", "spinnerTipsEnabled", "showTurnDuration", "vimMode",
})
#: A key path that looks secret — its value is NEVER shown, even if its last segment is plain.
SECRET_RE = re.compile(r"(env|token|key|secret|auth|apikeyhelper|credential|password|passwd|"
                       r"oauth|cookie|session|bearer|private)", re.IGNORECASE)

_MAX_DEPTH = 4
_MAX_PLAIN_CHARS = 60


# ------------------------------------------------------------------------- fingerprint
@dataclass
class Snapshot:
    """A read-only fingerprint: ``{runtime: {path: {keypath: (digest, plain_value_or_None)}}}``.
    A file that could not be parsed carries the single key ``<file>`` (its whole-content digest).
    ``trust``: ``{(runtime, path, key): tuple(entries)}`` for the :data:`TRUST_LISTS` keys — held in
    memory only, to tell the train's own trust answer from any other change; never printed."""
    files: dict = field(default_factory=dict)
    trust: dict = field(default_factory=dict)


def _home(path: str) -> str:
    if path.startswith("~/.hermes/") and os.environ.get("HERMES_HOME"):
        return os.path.join(os.path.expanduser(os.environ["HERMES_HOME"]), path[len("~/.hermes/"):])
    return os.path.expanduser(path)


def _load(path: str, fmt: str):
    full = _home(path)
    if not os.path.isfile(full):
        return None
    with open(full, "rb") as fh:                         # READ-ONLY — the only access there is
        raw = fh.read()
    try:
        if fmt == "json":
            return json.loads(raw.decode("utf-8"))
        if fmt == "toml":
            import tomllib
            return tomllib.loads(raw.decode("utf-8"))
        if fmt == "yaml":
            import yaml
            data = yaml.safe_load(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {"<file>": hashlib.sha256(raw).hexdigest()}
    except Exception:  # noqa: BLE001 — unparseable: compare the whole file by digest
        pass
    return {"<file>": hashlib.sha256(raw).hexdigest()}


def _seg(key: str) -> str:
    """One key-path segment; a segment with a dot, a slash of either kind or a space is quoted
    (a path inside a table). A Windows path such as ``C:\\Users\\me\\game`` has no dot or ``/``,
    so without the backslash rule codex's ``projects."<cwd>".trust_level`` never matched there and
    the train's own trust answer read as settings drift."""
    k = str(key)
    return f'"{k}"' if ("." in k or "/" in k or "\\" in k or " " in k) else k


def _flatten(obj, prefix: str = "", depth: int = 0, out: Optional[dict] = None) -> dict:
    out = {} if out is None else out
    if isinstance(obj, dict) and depth < _MAX_DEPTH and obj:
        for k, v in obj.items():
            _flatten(v, f"{prefix}.{_seg(k)}" if prefix else _seg(k), depth + 1, out)
    else:
        out[prefix or "<root>"] = obj
    return out


def _plain(keypath: str, value):
    """The value to SHOW for ``keypath`` — ``None`` unless the key is on the plain allow-list, its
    path does not look secret, and the value is a short scalar."""
    head, _, last = keypath.rpartition(".")
    last = last.strip('"')
    if last not in PLAIN_KEYS or SECRET_RE.search(head):
        return None
    if isinstance(value, (bool, int, float)) or (isinstance(value, str)
                                                 and len(value) <= _MAX_PLAIN_CHARS):
        return value
    return None


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _keys_of(path: str, fmt: str, filt: str, trust_keys: tuple = (),
             trust_out: Optional[dict] = None) -> dict:
    data = _load(path, fmt)
    if data is None:
        return {}
    flat = _flatten(data) if isinstance(data, dict) else {"<root>": data}
    out = {}
    for k, v in flat.items():
        if filt == "claude_state" and _CLAUDE_STATE_RE.match(k):
            continue
        out[k] = (_digest(v), _plain(k, v))
        if trust_out is not None and k in trust_keys and isinstance(v, list) \
                and all(isinstance(x, str) for x in v):
            trust_out[k] = tuple(v)
    return out


def take(runtimes: Iterable[str]) -> Snapshot:  # TRAIN-MODULE: settings-drift fingerprint (READ-ONLY) — see docs/archive/CREW_TRAIN_PLAN.md
    """Fingerprint each runtime's own settings files — read-only. Never raises: an unreadable file
    is recorded as absent."""
    snap = Snapshot()
    for rt in dict.fromkeys(str(r or "").strip().lower() for r in runtimes):
        files = {}
        for path, fmt, filt in SOURCES.get(rt, ()):
            lists: dict = {}
            try:
                files[path] = _keys_of(path, fmt, filt, TRUST_LISTS.get(rt, ()), lists)
            except Exception:  # noqa: BLE001 — a settings read must never cost a departure
                files[path] = {}
            for k, entries in lists.items():
                snap.trust[(rt, path, k)] = entries
        snap.files[rt] = files
    return snap


# ------------------------------------------------------------------------------ the diff
@dataclass
class Change:
    runtime: str
    path: str
    key: str
    kind: str                  # added | removed | changed
    before: object = None      # the PLAIN value, or None when hidden / absent
    after: object = None
    hidden: bool = False

    def line(self, stage: str) -> str:
        """``settings drift: claude "tui" changed (unset → "fullscreen") in ~/.claude/settings.json
        during CO boot — not written by the train``."""
        if self.hidden:
            what = f"{self.kind} (value hidden)"
        else:
            b = "unset" if self.kind == "added" else json.dumps(self.before)
            a = "unset" if self.kind == "removed" else json.dumps(self.after)
            what = f"{self.kind} ({b} → {a})"
        return (f"⚠ settings drift: {self.runtime} \"{self.key}\" {what} in {self.path} during "
                f"{stage} — not written by the train")


def _expected(runtime: str, key: str, cwd: str) -> bool:
    """True iff ``key`` is EXACTLY one of the paths the train's own setup writes for ``runtime``."""
    for path in EXPECTED.get(runtime, ()):
        if "<cwd>" in path and not cwd:
            continue
        rx = re.escape(path).replace(re.escape("<cwd>"), re.escape(cwd))
        rx = rx.replace(re.escape("<model>"), r'(?:"[^"]+"|[^."]+)')
        if re.fullmatch(rx, key):
            return True
    return False


def _norm_dir(p: str) -> str:
    p = os.path.expanduser(str(p or "").strip())
    return p.rstrip("/") or p


def _trust_answer(old: Optional[tuple], new: Optional[tuple], cwds: list, *,
                  was_absent: bool) -> bool:
    """True iff a :data:`TRUST_LISTS` key changed ONLY by the train's own trust answer: nothing was
    removed and every entry added is one of this pane's folders (``cwds``, raw and realpath).
    Anything else — no list to compare, an entry dropped, a folder that is not this pane's — is
    False, so it is reported as drift."""
    if new is None or not cwds or (old is None and not was_absent):
        return False
    mine = {_norm_dir(c) for c in cwds if c}
    before = {_norm_dir(x) for x in (old or ())}
    after = {_norm_dir(x) for x in new}
    added = after - before
    return before <= after and bool(added) and added <= mine


def _repo_roots(cwd: str) -> list:
    """The git roots a trust answer given in ``cwd`` may record instead of ``cwd`` itself.

    codex trusts the REPOSITORY ROOT ("Trusting will apply to the repository root"), and for a
    train worktree (``<repo>/.train-worktrees/<run_id>``) that is the main checkout, ``<repo>``:
    a first run in a fresh repo wrote ``projects."<repo>".trust_level`` and raised "Departure
    needs calibration" (cloud Apple Silicon Mac, 2026-11-27). Only the pane's own repo is added,
    so a trust entry for any other folder is still drift. No git, or not a repo: ``[]``.
    """
    import subprocess
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--path-format=absolute",
                            "--show-toplevel", "--git-common-dir"],
                           capture_output=True, text=True, encoding="utf-8", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    lines = r.stdout.splitlines() if r.returncode == 0 else []
    roots = lines[:1]
    if len(lines) > 1 and os.path.basename(lines[1].rstrip("/")) == ".git":
        roots.append(os.path.dirname(lines[1].rstrip("/")))
    return roots


def _volatile(runtime: str, key: str) -> bool:
    return any(re.fullmatch(p, key) for p in VOLATILE.get(runtime, ()))


def changes(before: Snapshot, after: Snapshot, *, cwds: Iterable[str] = ()) -> list:
    """Every added / removed / changed settings key the train's own setup does not explain."""
    cwds = [c for c in cwds if c]
    dirs = cwds + [r for c in cwds for r in _repo_roots(c)]
    cwd_list = list(dict.fromkeys(x for c in dirs for x in (c, os.path.realpath(c))))
    out: list = []
    for rt, files in after.files.items():
        for path, keys in files.items():
            old = (before.files.get(rt) or {}).get(path, {})
            for k in sorted(set(old) | set(keys)):
                if _volatile(rt, k) or any(_expected(rt, k, c) for c in (cwd_list or [""])):
                    continue
                o, n = old.get(k), keys.get(k)
                if o == n:
                    continue
                kind = "added" if o is None else "removed" if n is None else "changed"
                if kind == "changed" and o[0] == n[0]:
                    continue
                if n is not None and _trust_answer(before.trust.get((rt, path, k)),
                                                   after.trust.get((rt, path, k)), cwd_list,
                                                   was_absent=o is None):
                    continue
                hidden = ((o is not None and o[1] is None) or (n is not None and n[1] is None))
                out.append(Change(runtime=rt, path=path, key=k, kind=kind,
                                  before=None if o is None else o[1],
                                  after=None if n is None else n[1], hidden=hidden))
    return out


def drift_lines(before: Snapshot, after: Snapshot, *, stage: str,
                cwds: Iterable[str] = ()) -> list:
    """The loud lines for every unexplained change between two snapshots (``[]`` = no drift)."""
    return [c.line(stage) for c in changes(before, after, cwds=cwds)]

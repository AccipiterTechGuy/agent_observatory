"""popup_log.py — ONE JSON line for every pop-up the guard sees and every write it refuses.

WHY (owner, 2026-11-28: "log all pop-ups when they happen and what specifically"). Until now a
pop-up the guard met lived only in the hold it caused, quoted as a 600-character excerpt; a pop-up
it answered or waited on left nothing at all, and the screen of an ENGINE ERROR had to be rebuilt
by hand from ``obs.log`` before it could become a fixture (run 2026-11-27_0007, 00:06). This module
writes, per event, one JSON line:

* to a LOCAL DAILY FILE for everything that drives a pane — the train, the Crew Deck driver, the
  loop engine, the boot gate and the departure pre-flight: ``<pane_logs>/popups/popups-<date>.jsonl``
  (``pane_logs/`` is the suite's gitignored log store; kept :data:`KEEP_DAYS` days, pruned here);
* for a train run, ALSO to ``train_runs/<run id>/popups.jsonl``, with one short line in the run's
  own log (``pop-up: <what> on the <ROLE> pane -> <decision>``) so the card's log shows it.

Fields: ``time`` (local) and ``utc``; ``system`` (train / crew / loop / preflight / boot), ``run``
(run or crew id), ``role`` (seat or role), ``pane``, ``cli`` and ``cli_version`` when known; ``what``
(a catalogue entry id, ``unknown``, ``own-text-not-recognised``, ``read-failed: <why>``, or a
delivery check ``delivery:<kind>``); ``decision`` (``answered: <row or key>``, ``waiting``,
``refused``, ``held``, ``gone``, ``DELIVERED``, ``NOT DELIVERED: <why>``); ``reason``. For every
refusal, unknown screen or hold the WHOLE screen is saved as a text file beside the log and its
path is in the line (``screen``) — it can become a fixture with no reconstruction.

No flooding: the same pop-up on the same pane, unchanged (same what, decision and text), is
logged ONCE; when it goes away (or something else replaces it) one more line says how many reads
saw it (``decision: gone``, ``count``). Never written: environment values or key files — only the
screen a pane showed and the guard's own words. Everything stays on this machine (files are
created owner-only, ``0600`` in a ``0700`` folder).

WHO KNOWS WHAT. The send funnel (``observatory.actions``) knows only a pane id; the engines know
the system, run and seat. An engine :func:`bind` s its pane once (spawn / brief), and every event
on that pane — the funnel's included — carries that context. The funnel itself writes no file
(``observatory/`` is read-only by its AST self-check): it calls a hook, and :func:`install` sets
that hook to :func:`funnel_event` in every process that drives panes.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("agent_observatory.popup_log")

#: How long the daily files (and the screens saved beside them) are kept.
KEEP_DAYS = 30
#: The systems a line can name.
SYSTEMS = ("train", "crew", "loop", "preflight", "boot")
#: The decisions that save the whole screen beside the log.
_SAVE_SCREEN = ("refused", "held")

_lock = threading.RLock()
_bound: dict = {}          # pane id -> context (system, run, role, cli, cli_version, run_dir, run_log)
_last: dict = {}           # pane id -> {"key", "count", "line"} of the last DEDUPED event
_pruned_on: Optional[str] = None


# ------------------------------------------------------------------------------- where
def _suite_root() -> Path:
    return Path(__file__).resolve().parents[2]


def log_dir() -> Path:
    """Where the daily files live: ``OBSERVATORY_POPUP_LOG_DIR``, else ``popups/`` under the
    suite's log store (``OBSERVATORY_RECORDER_DIR``, default ``<suite>/pane_logs`` — gitignored,
    and redirected to a temp folder for every test)."""
    explicit = os.environ.get("OBSERVATORY_POPUP_LOG_DIR")
    if explicit:
        return Path(explicit)
    store = os.environ.get("OBSERVATORY_RECORDER_DIR") or str(_suite_root() / "pane_logs")
    return Path(store) / "popups"


def _daily_file(now: _dt.datetime) -> Path:
    return log_dir() / f"popups-{now.strftime('%Y-%m-%d')}.jsonl"


# ------------------------------------------------------------------------------- context
def bind(pane_id, *, system: str, run_id: str = "", role: str = "", cli: str = "",
         cli_version: str = "", run_dir=None, run_log: Optional[Callable[[str], None]] = None) -> None:
    """Say who drives ``pane_id``: every later event on it carries this context. ``run_dir`` (a
    train run's folder) adds the run's own ``popups.jsonl``; ``run_log(text)`` appends one short
    line to the run's log."""
    pid = str(pane_id or "")
    if not pid:
        return
    with _lock:
        _bound[pid] = {"system": str(system or ""), "run": str(run_id or ""), "role": str(role or ""),
                       "cli": str(cli or ""), "cli_version": str(cli_version or ""),
                       "run_dir": str(run_dir) if run_dir else "", "run_log": run_log}


def unbind(pane_id=None) -> None:
    """Forget one pane's context (or every pane's) and its dedupe state."""
    with _lock:
        if pane_id is None:
            _bound.clear()
            _last.clear()
        else:
            _bound.pop(str(pane_id), None)
            _last.pop(str(pane_id), None)


def context(pane_id) -> dict:
    with _lock:
        return dict(_bound.get(str(pane_id or ""), {}))


# ------------------------------------------------------------------------------- writing
def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or ""))[:60].strip("-") or "screen"


#: What only a CLOCK changes on an otherwise unchanged pop-up: a time of day (``12:01``,
#: ``12:01:07 PM``), an elapsed duration (``12s``, ``1m 30s``, ``250ms``, ``3 min``) and a spinner
#: frame (braille, or claude's ``✻ ✽ ✶ ✳ ✢``). Every other digit is MEANING — a percentage left, a
#: count, a numbered row — and a change there is a new sighting (audit rework #1).
_CLOCK_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AaPp][Mm])?\b")
_DURATION_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s?(?:ms|s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?)\b")
_SPINNER_RE = re.compile(r"[\u2800-\u28ff✻✽✶✳✢]")


def _norm_key(text) -> str:
    """What makes two sightings "the same pop-up, unchanged": its text with whitespace flattened,
    and only a ticking clock, an elapsed time or a spinner frame normalised — a timer behind a
    menu is not a new pop-up on every poll, a percentage or a count that changed is."""
    t = " ".join(str(text or "").split())
    return _SPINNER_RE.sub("*", _DURATION_RE.sub("<d>", _CLOCK_RE.sub("<t>", t)))


# ------------------------------------------------------------------------------- redaction
# SAFETY: every screen and every text field is redacted before it is written —
# :func:`common.redact.redact` (shared with the send funnel's diagnostics).
from common.redact import redact  # noqa: E402 — kept beside its only use, documented above

#: A CLI's version as its OWN boot banner prints it — read from a saved screen when the engine did
#: not know it (``cli_version``). Only these exact banner shapes; nothing is guessed.
_BANNER_VERSION = {
    "claude": re.compile(r"Claude Code v(\d+\.\d+\.\d+)"),
    "codex": re.compile(r"OpenAI Codex \(v(\d+\.\d+\.\d+)\)"),
    "hermes": re.compile(r"Hermes Agent v(\d+\.\d+\.\d+)"),
}


def banner_version(cli: str, screen) -> str:
    """The version ``cli``'s boot banner shows on ``screen`` (the last one), else ``""``."""
    rx = _BANNER_VERSION.get(str(cli or "").strip().lower())
    if rx is None or not screen:
        return ""
    found = rx.findall(str(screen))
    return found[-1] if found else ""


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _append(path: Path, line: dict) -> None:
    _private_dir(path.parent)
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")


def _save_screen(screen: str, now: _dt.datetime, pane: str, what: str) -> str:
    """Save the WHOLE screen (redacted, never cut) beside the log; return its path. Named by its
    content, so the same screen seen again is stored once and every line still points at it."""
    import hashlib
    text = redact(screen)
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    folder = log_dir() / "screens" / now.strftime("%Y-%m-%d")
    _private_dir(folder)
    path = folder / f"{_slug(pane)}_{_slug(what)}_{digest}.txt"
    if path.is_file():
        return str(path)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return str(path)


def _run_log_text(line: dict) -> str:
    role = line.get("role") or "?"
    what, decision = line.get("what", ""), line.get("decision", "")
    if what.startswith("delivery:"):
        kind = what.split(":", 1)[1] or "message"
        who = {"train": "train's", "boot": "train's", "crew": "Crew Deck's",
               "loop": "loop engine's", "preflight": "pre-flight's"}.get(line.get("system"),
                                                                        "engine's")
        noun = {"turn": "turn message", "briefing": "briefing", "setup": "setup line",
                "message": "message"}.get(kind, f"{kind} message")
        msg = f"the {who} {noun} to the {role} pane"
        if decision == "DELIVERED":
            return f"DELIVERED — {msg}" + (f" ({line['reason']})" if line.get("reason") else "")
        return f"{decision} — {msg}"
    tail = f" (seen on {line['count']} reads)" if decision == "gone" and line.get("count") else ""
    return f"pop-up: {what} on the {role} pane -> {decision}{tail}"


def _write(line: dict, ctx: dict) -> None:
    now = _dt.datetime.now().astimezone()
    try:
        _prune_once(now)
        _append(_daily_file(now), line)
    except Exception as exc:  # noqa: BLE001 — a log line is never worth a failed send
        log.warning("pop-up log: could not write the daily file: %s", exc)
    run_dir = ctx.get("run_dir")
    if run_dir:
        try:
            _append(Path(run_dir) / "popups.jsonl", line)
        except Exception as exc:  # noqa: BLE001
            log.warning("pop-up log: could not write %s/popups.jsonl: %s", run_dir, exc)
    hook = ctx.get("run_log")
    if hook is not None:
        try:
            hook(_run_log_text(line))
        except Exception as exc:  # noqa: BLE001
            log.warning("pop-up log: could not write the run log line: %s", exc)


def record(pane_id, *, what: str, decision: str, reason: str = "", screen: Optional[str] = None,
           key: str = "", dedupe: bool = True, save: Optional[bool] = None,
           **override) -> Optional[dict]:
    """Log one event on ``pane_id`` — returns the line written, or ``None`` when it was the same
    unchanged pop-up as the last event on that pane (counted, not written again).

    ``key``: what makes two sightings "the same pop-up" besides ``what`` and ``decision`` (its
    excerpt; default the reason). ``save``: save the whole ``screen`` beside the log (default: for
    a refusal, a hold, and an ``unknown`` screen). ``override``: context fields for this line only
    (``system``, ``run``, ``role``, ``cli``, ``cli_version``)."""
    pid = str(pane_id or "")
    what, decision = str(what or ""), str(decision or "")
    now = _dt.datetime.now().astimezone()
    with _lock:
        ctx = dict(_bound.get(pid, {}))
        for k, v in override.items():
            if k in ("system", "run", "role", "cli", "cli_version") and v:
                ctx[k] = str(v)
        sig = (what, decision, _norm_key(key or reason))
        prev = _last.get(pid)
        closing = None
        if dedupe:
            # a SIGHTING: the same one again is counted; a different one closes the last (its
            # count) and becomes the one counted. An ACTION (dedupe=False: an answer, a delivery
            # check, a hold) is always written and leaves the sighting being counted alone.
            if prev is not None and prev["key"] == sig:
                prev["count"] += 1
                return None
            closing = _closing_line(pid, prev) if prev is not None else None
            _last[pid] = {"key": sig, "count": 1, "line": None}
    if closing is not None:
        _write(closing, ctx)
    if not ctx.get("cli_version") and screen:
        ctx["cli_version"] = banner_version(ctx.get("cli", ""), screen)
    line = {"time": now.isoformat(timespec="milliseconds"),
            "utc": now.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds")
                      .replace("+00:00", "Z"),
            "system": ctx.get("system", ""), "run": ctx.get("run", ""), "role": ctx.get("role", ""),
            "pane": pid, "cli": ctx.get("cli", ""), "cli_version": ctx.get("cli_version", ""),
            "what": redact(what), "decision": redact(decision), "reason": redact(reason)}
    for k in ("run", "role", "cli", "cli_version"):
        line[k] = redact(line[k])
    want = save if save is not None else (decision in _SAVE_SCREEN
                                          or what in ("unknown", "own-text-not-recognised"))
    if want and screen is not None:
        try:
            line["screen"] = _save_screen(screen, now, pid, line["what"])   # the REDACTED what
        except Exception as exc:  # noqa: BLE001
            log.warning("pop-up log: could not save the screen: %s", exc)
    with _lock:
        if dedupe and pid in _last and _last[pid]["key"] == sig:
            _last[pid]["line"] = line
    _write(line, ctx)
    return line


def _closing_line(pid: str, prev: dict) -> Optional[dict]:
    """The line that closes a deduped event seen more than once (``decision: gone``)."""
    first = prev.get("line")
    if not first or prev.get("count", 1) < 2:
        return None
    now = _dt.datetime.now().astimezone()
    return {**{k: first.get(k, "") for k in ("system", "run", "role", "pane", "cli", "cli_version",
                                             "what")},
            "time": now.isoformat(timespec="milliseconds"),
            "utc": now.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds")
                      .replace("+00:00", "Z"),
            "decision": "gone", "count": prev["count"],
            "reason": f"'{first.get('decision', '')}' seen on {prev['count']} reads, unchanged"}


def seen_none(pane_id) -> Optional[dict]:
    """A reader saw NO pop-up on ``pane_id``: the last deduped event there has gone away — one
    line with its count when it was seen more than once. Returns that line (or ``None``)."""
    pid = str(pane_id or "")
    with _lock:
        prev = _last.pop(pid, None)
        ctx = dict(_bound.get(pid, {}))
    if prev is None:
        return None
    closing = _closing_line(pid, prev)
    if closing is not None:
        _write(closing, ctx)
    return closing


# ------------------------------------------------------------------------------- answering passes
def _row_answered(popup_id: str) -> str:
    """``answered: <row or key>`` for one catalogue entry the answerer answered."""
    from common import popups
    p = popups.entry(popup_id)
    if p is None:
        return "answered"
    if p.kind == popups.DISMISS:
        return "answered: Esc"
    return f"answered: {p.answer}" if p.answer else "answered"


def log_answered(pane_id, res, *, waiting_as: str = "refused", **override) -> None:
    """The line for the pop-up an answering pass ``res`` (:class:`common.popups.Answered`)
    refused to touch (``waiting_as``), with the screen. Its ANSWERS are not logged here: the send
    funnel logs each one when its key actually LANDS (``answered: <row or key>``) — never an
    answer whose key was refused (audit rework #1). Never raises."""
    try:
        blocked = getattr(res, "blocked", None)
        if blocked is not None:
            # the view's OWN words (it may carry why the machine's text is no longer its own)
            record(pane_id, what=blocked.what or "unknown", decision=waiting_as,
                   reason=f"{blocked.describe()} — no key was sent to it",
                   screen=str(getattr(res, "screen", "") or ""), key=blocked.excerpt, **override)
    except Exception as exc:  # noqa: BLE001 — a log line is never worth a failed gate
        log.warning("pop-up log: answering pass not logged: %s", exc)


def sighting(pane_id, view, screen: str = "", *, read_ok: bool = True, **override) -> None:
    """What a guard reader SAW on one read of ``pane_id`` (boot gate, send gate, answerer, Crew
    Deck, pre-flight, turn loop): a pop-up showing is a ``waiting`` sighting (logged once while it
    stays unchanged, the screen saved for an unknown one); a clear read closes the last sighting
    (its count); a read that failed is ``read-failed: <why>``. Never raises."""
    try:
        if not read_ok:
            why = ""
            try:
                from observatory import ptyd_client   # lazy: common/ never imports it at load
                why = ptyd_client.last_read_failure()
            except Exception:  # noqa: BLE001
                why = ""
            if why:                  # ptyd said the read FAILED; an empty answer otherwise is a
                record(pane_id, what=f"read-failed: {why}", decision="waiting",   # blank screen
                       reason="the guard could not read the pane's screen", **override)
                return
        if view is None or not getattr(view, "showing", False):
            seen_none(pane_id)
            return
        what = getattr(view, "what", "") or "unknown"
        record(pane_id, what=what, decision="waiting", reason=view.describe(), screen=screen,
               key=getattr(view, "excerpt", "") or what, **override)
    except Exception as exc:  # noqa: BLE001 — a log line is never worth a failed gate
        log.warning("pop-up log: sighting not logged: %s", exc)


# ------------------------------------------------------------------------------- the funnel hook
def funnel_event(event: dict) -> None:
    """The hook ``observatory.actions`` calls (:func:`install`): a refused automated write, or a
    delivery check. Never raises."""
    try:
        if event.get("clear"):
            seen_none(event.get("pane", ""))
            return
        record(event.get("pane", ""), what=event.get("what", ""),
               decision=event.get("decision", ""), reason=event.get("reason", ""),
               screen=event.get("screen"), key=event.get("key", ""),
               dedupe=bool(event.get("dedupe", True)), save=event.get("save"),
               cli=event.get("cli", ""))
    except Exception as exc:  # noqa: BLE001 — a log line is never worth a failed send
        log.warning("pop-up log: funnel event dropped: %s", exc)


def install() -> None:
    """Point the send funnel's pop-up hook at :func:`funnel_event` (idempotent). Called by every
    package that drives panes (the train, the Crew Deck driver, the loop engine sender) so the
    funnel's refusals are logged in whichever process makes them."""
    try:
        from observatory import actions   # lazy: common/ never imports observatory at load
    except Exception:  # noqa: BLE001
        return
    setter = getattr(actions, "set_popup_event_hook", None)
    if setter is not None:
        setter(funnel_event)


# ------------------------------------------------------------------------------- pruning
def _prune_once(now: _dt.datetime) -> None:
    global _pruned_on
    today = now.strftime("%Y-%m-%d")
    if _pruned_on == today:
        return
    _pruned_on = today
    prune(now=now)


def prune(*, now: Optional[_dt.datetime] = None, keep_days: int = KEEP_DAYS) -> int:
    """Delete daily files and screen folders older than ``keep_days`` days. Returns how many
    were removed. Only this module's own names are touched (``popups-<date>.jsonl`` and
    ``screens/<date>/``)."""
    now = now or _dt.datetime.now().astimezone()
    cutoff = (now - _dt.timedelta(days=keep_days)).strftime("%Y-%m-%d")
    root = log_dir()
    removed = 0
    if not root.is_dir():
        return 0
    for p in root.glob("popups-*.jsonl"):
        m = re.fullmatch(r"popups-(\d{4}-\d{2}-\d{2})\.jsonl", p.name)
        if m and m.group(1) < cutoff:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    shots = root / "screens"
    if shots.is_dir():
        for d in shots.iterdir():
            if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name) and d.name < cutoff:
                for f in d.iterdir():
                    try:
                        f.unlink()
                    except OSError:
                        pass
                try:
                    d.rmdir()
                    removed += 1
                except OSError:
                    pass
    return removed


# ------------------------------------------------------------------------------- reading
def read_lines(path) -> list:
    """The JSON lines of one pop-up log file (a run's ``popups.jsonl`` or a daily file); a line
    that does not parse is skipped. Read-only."""
    out = []
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def format_line(row: dict) -> str:
    """One pop-up log line as text, for the run's read-only listing."""
    t = str(row.get("time") or "")[11:19] or "?"
    who = f"{row.get('role') or '?'} {row.get('cli') or ''}".strip()
    ver = f" {row['cli_version']}" if row.get("cli_version") else ""
    count = f" ×{row['count']}" if row.get("count") else ""
    shot = f"\n      screen: {row['screen']}" if row.get("screen") else ""
    reason = f" — {row['reason']}" if row.get("reason") else ""
    return (f"{t}  {who}{ver} [{row.get('system') or '?'}] pane {row.get('pane') or '?'}: "
            f"{row.get('what') or '?'} -> {row.get('decision') or '?'}{count}{reason}{shot}")

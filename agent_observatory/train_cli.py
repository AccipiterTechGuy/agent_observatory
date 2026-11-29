# TRAIN-MODULE: trainctl — see /train + docs/archive/CREW_TRAIN_PLAN.md
"""train_cli — the AI's door to the Crew Train board, from the shell (T1.6).

The human drags spec cards on the ``/train`` page; an agent drives the SAME board
through this CLI. It is a THIN HTTP client over the running observatory's
``/api/train/*`` routes (default ``http://127.0.0.1:${OBSERVATORY_PORT:-8131}``) —
exactly the surface the web page uses — so the page and the CLI can never disagree
about a card: one store, one server. This module owns NO board state and NEVER
touches ``train/`` files or imports ``train_store`` directly (correct-by-
construction). Mirrors ``crew/cli.py``'s wrapper pattern (bash ``bin/trainctl`` →
this module) and its down/error/exit discipline.

Subcommands (argparse; ``trainctl <cmd> -h`` for each):
  list      board summary — per column: ``slug · title · sealed? · SU/CO/AU line``
  show      one card in full — spec text, loadout, status, sealed
  add       mint a new DESIGNING card (title + optional spec / spec-file / --repo).
            ``--spec-file`` ALSO records its path as ``spec_file`` (todo/→archive/ on ship)
  spec      replace a card's spec text (``--spec-file`` also records ``spec_file``, as above)
  loadout   patch a card's loadout — partial ``SU=agent:model:effort`` (only the
            given roles/fields change; ``auto`` clears model/effort, never agent).
            ``--track none|1..8`` sets the 🎫 dependency lane; ``--repo ~/…`` sets the
            📁 repo path (server tilde-normalises + validates; seal needs a real folder).
            ``--switch-after 1..5|default`` sets how many times back before this card's CO2
            takes over (``default`` follows Settings)
  seal      seal a card's loadout (the gate for ON RAILS)
  unseal    unseal a card's loadout
  move      move between the pre-departure columns (designing|loadout|on_rails);
            ``in_progress|blocked|shipped`` are engine-owned (T2) and refused here.
            ``--lane N`` puts an ON RAILS card on lane N (a 🎫 colour that already rides
            another lane takes the card there instead — the server says so)
  lanes     print the board's lane count, or set it: ``trainctl lanes 1|2|3`` (the SAME
            ``/api/train/lanes`` the ON RAILS lane lamps use)
  delete    delete a card (requires ``--yes``)
  settings  read/flip the board-level toggles (autofeed, merge-on-pass, push-on-merge,
            autoclose-panes, autoclose-delay, coder-switch-after) — the SAME ``/api/train/settings`` GET/POST
            the Settings page and the /train AUTO-FEED button use

Exit codes: 0 ok · 1 a server refusal (its error text is printed to stderr) · 2 the
observatory is not running. Validation of agents/models/efforts is the SERVER's job
(the stale-list guard lives there); this client never pre-validates those lists.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import httpx

#: The train's three crew roles (CREW_TRAIN_PLAN.md "Card anatomy"). Loadout tokens
#: address these keys; anything else is a client-side shape error.
ROLE_KEYS = ("SU", "CO", "AU")
#: The OPTIONAL seats a loadout may name on top (the store's ``OPTIONAL_ROLE_KEYS``): ``CO2``,
#: the second coder. ``CO2=none`` clears it; it is printed only when set.
OPTIONAL_ROLE_KEYS = ("CO2",)

#: The three pre-departure columns the CLI may drop a card into. The remaining
#: statuses below are OWNED by the T2 conveyor engine — a human/agent never sets
#: them by hand, so ``move`` refuses them before any server call.
MOVE_COLUMNS = ("designing", "loadout", "on_rails")
ENGINE_OWNED = ("in_progress", "blocked", "shipped")

#: ``auto`` = omit that setup line (the store's model/effort sentinel). Shown as a
#: bare agent name in the compact loadout line; it is NEVER a valid agent.
AUTO = "auto"

_DEFAULT_TIMEOUT = 30.0


# ---- transport --------------------------------------------------------------
def _port() -> str:
    return os.environ.get("OBSERVATORY_PORT", "8131")


def _base_url() -> str:
    """Base URL of the running observatory — same env/default ``crewctl`` uses."""
    host = os.environ.get("OBSERVATORY_HOST", "127.0.0.1")
    base = os.environ.get("TRAINCTL_BASE", f"http://{host}:{_port()}")
    return base.rstrip("/")


def _client(timeout: float = _DEFAULT_TIMEOUT) -> httpx.Client:
    return httpx.Client(base_url=_base_url(), timeout=timeout)


def _die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    print(f"trainctl: {msg}", file=sys.stderr)
    raise SystemExit(code)


def _down() -> "NoReturn":  # type: ignore[name-defined]
    # Report the endpoint we ACTUALLY tried (honours a TRAINCTL_BASE override), as a
    # bare :port when it has one so the message stays the familiar ":8031" shape.
    parsed = urlparse(_base_url())
    where = f":{parsed.port}" if parsed.port else _base_url()
    _die(f"observatory not running on {where} — start it with restart_observatory.sh", 2)


def _err_text(r: httpx.Response) -> str:
    """The server's error message for a non-200 — its ``error`` field, else the body."""
    try:
        body = r.json()
        if isinstance(body, dict) and body.get("error"):
            return str(body["error"])
    except Exception:  # noqa: BLE001
        pass
    return (r.text or f"HTTP {r.status_code}").strip()[:800]


def _get(path: str) -> dict:
    try:
        with _client() as c:
            r = c.get(path)
    except httpx.HTTPError:
        _down()
    if r.status_code != 200:
        _die(_err_text(r))
    return r.json()


def _post(path: str, payload: dict | None = None) -> httpx.Response:
    try:
        with _client() as c:
            r = c.post(path, json=payload) if payload is not None else c.post(path)
    except httpx.HTTPError:
        _down()
    return r


def _mutate_body(path: str, payload: dict | None = None) -> dict:
    """POST a mutation; return the whole ``ok`` response body. Any non-200/``ok:false`` → exit 1."""
    r = _post(path, payload)
    if r.status_code != 200:
        _die(_err_text(r))
    body = r.json()
    if not isinstance(body, dict) or not body.get("ok"):
        _die(_err_text(r))
    return body


def _mutate(path: str, payload: dict | None = None) -> dict:
    """POST a mutation; return the stored card. Any non-200/``ok:false`` → exit 1."""
    return _mutate_body(path, payload).get("card", {}) or {}


# ---- board reads ------------------------------------------------------------
def _state() -> dict:
    d = _get("/api/train/state")
    if not d.get("ok"):
        _die(d.get("error", "board state unavailable"))
    return d


def _find_card(slug: str) -> dict:
    """The current card for ``slug`` from board state, or exit 1 if absent."""
    for c in _state().get("cards", []):
        if c.get("slug") == slug:
            return c
    _die(f"no card: {slug}")


# ---- formatting -------------------------------------------------------------
def _fmt_role(role: dict) -> str:
    """``claude:opus:high`` — dropping model/effort that are ``auto`` (the omit sentinel)."""
    parts = [str(role.get("agent") or "?")]
    for fld in ("model", "effort"):
        v = role.get(fld)
        if v and v != AUTO:
            parts.append(str(v))
    return ":".join(parts)


def _loadout_line(card: dict) -> str:
    lo = card.get("loadout") or {}
    keys = [*ROLE_KEYS, *(k for k in OPTIONAL_ROLE_KEYS if lo.get(k))]
    return " · ".join(f"{k}={_fmt_role(lo.get(k) or {})}" for k in keys)


def _print_warnings(body: dict) -> None:
    """The server's advisory loadout warnings (never a refusal) — e.g. CO2 = AU's model."""
    for w in (body or {}).get("warnings") or []:
        print(f"  ⚠ warning: {w}")


def _switch_str(card: dict) -> str:
    """How many times back before the card's CO2 takes over, as this card has it."""
    n = card.get("coder_switch_after")
    return "the Settings number of times back" if n is None else f"{n} times back (this card)"


def _track_str(card: dict) -> str:
    """``T3`` for a tracked card, ``— none —`` for an independent (untracked) one."""
    t = card.get("track")
    return f"T{t}" if isinstance(t, int) and not isinstance(t, bool) else "— none —"


# ---- loadout token parsing --------------------------------------------------
def _parse_assignment(tok: str) -> tuple[str, dict]:
    """``SU=agent:model:effort`` → ``("SU", {agent,model,effort present})``.

    An OMITTED (empty) colon segment leaves that field unchanged — ``SU=codex``
    changes only the agent, ``SU=::high`` only the effort, ``SU=:opus`` only the
    model. Values are passed through untouched (``auto`` clears a model/effort;
    an invalid/``auto`` agent is left for the SERVER to reject — no client-side
    list check, so the stale-list guard stays server-side).

    An OPTIONAL seat (``CO2``) also takes ``CO2=none`` (or ``null``), which CLEARS it:
    returned as ``("CO2", None)``.
    """
    if "=" not in tok:
        _die(f"bad loadout token {tok!r} — expected ROLE=agent:model:effort")
    role, rest = tok.split("=", 1)
    role = role.strip().upper()
    if role not in ROLE_KEYS and role not in OPTIONAL_ROLE_KEYS:
        _die(f"unknown role {role!r} in {tok!r} — expected one of "
             f"{'/'.join((*ROLE_KEYS, *OPTIONAL_ROLE_KEYS))}")
    if role in OPTIONAL_ROLE_KEYS and rest.strip().lower() in ("none", "null"):
        return role, None
    segs = rest.split(":")
    if len(segs) > 3:
        _die(f"too many fields in {tok!r} — expected ROLE=agent:model:effort")
    fields: dict = {}
    for name, val in zip(("agent", "model", "effort"), segs):
        val = val.strip()
        if val:  # empty segment = leave this field as it is
            fields[name] = val
    if not fields:
        _die(f"no fields given in {tok!r} — e.g. SU=claude:opus:high")
    return role, fields


def _parse_track(raw: str):
    """``none``/``null``/`` `` → ``None``; a bare ``1..8`` → int; anything else is passed
    THROUGH unchanged for the SERVER to reject (validation/range guard stays server-side)."""
    t = str(raw).strip().lower()
    if t in ("none", "null", ""):
        return None
    try:
        return int(t)
    except ValueError:
        return raw  # let the server refuse with its own message


def _parse_switch_after(raw: str):
    """``default`` → ``None`` (follow Settings); a number or garbage as :func:`_parse_track`."""
    return None if str(raw).strip().lower() == "default" else _parse_track(raw)


# ---- subcommands ------------------------------------------------------------
def cmd_list(args) -> int:
    d = _state()
    if args.json:
        print(json.dumps(d.get("cards", []), indent=2, ensure_ascii=False))
        return 0
    cards = d.get("cards", [])
    statuses = d.get("statuses") or MOVE_COLUMNS
    by: dict = {}
    for c in cards:
        by.setdefault(c.get("status"), []).append(c)
    for st in statuses:
        col = by.get(st, [])
        print(f"== {st.upper()} ({len(col)}) ==")
        for c in col:
            seal = "sealed" if c.get("sealed") else "unsealed"
            extra = ""
            if c.get("track"):
                extra += f" · 🎫{_track_str(c)}"
            if c.get("repo_path"):
                extra += f" · 📁{c['repo_path']}"
            lanes = (d.get("board") or {}).get("lanes") or 1
            if lanes > 1 and st in ("on_rails", "in_progress", "blocked"):
                lane = c.get("lane") if isinstance(c.get("lane"), int) and c["lane"] <= lanes else 1
                extra += f" · 🛤 lane {lane}"
            print(f"  {c.get('slug','?')} · {c.get('title','')} · {seal} · {_loadout_line(c)}{extra}")
    return 0


def cmd_show(args) -> int:
    card = _find_card(args.slug)
    if args.json:
        print(json.dumps(card, indent=2, ensure_ascii=False))
        return 0
    print(f"slug:     {card.get('slug','')}")
    print(f"title:    {card.get('title','')}")
    print(f"short:    {card.get('short_title') or '(unset — the board shows the title)'}")
    print(f"status:   {card.get('status','')}")
    print(f"sealed:   {bool(card.get('sealed'))}")
    print(f"loadout:  {_loadout_line(card)}")
    print(f"track:    {_track_str(card)}")
    if (card.get("loadout") or {}).get("CO2"):
        print(f"switch:   CO2 takes over after {_switch_str(card)}")
    print(f"repo:     {card.get('repo_path') or '(unset)'}")
    print(f"spec_file: {card.get('spec_file') or '(unset)'}")
    print("spec:")
    spec = card.get("spec") or ""
    if spec:
        for line in spec.splitlines():
            print(f"  {line}")
    else:
        print("  (empty)")
    return 0


def _read_spec(args, *, required: bool = False) -> str:
    """Spec text from ``--spec`` or ``--spec-file`` (mutually exclusive via argparse)."""
    if args.spec is not None:
        return args.spec
    if args.spec_file is not None:
        p = Path(args.spec_file)
        try:
            return p.read_text(encoding="utf-8")
        except OSError as exc:
            _die(f"cannot read spec file {p}: {exc}")
    if required:
        _die('provide the spec: --spec "…" or --spec-file FILE')
    return ""


def cmd_add(args) -> int:
    # A spec is OPTIONAL by design: the store accepts a spec-less card (DESIGNING is
    # words-only, but a title-only placeholder to fill in later is valid) — `trainctl
    # spec <slug>` fills it afterwards, matching the page's create-then-write flow.
    spec = _read_spec(args)
    payload = {"title": args.title, "spec": spec}
    # 📄 --spec-file records ITS OWN PATH (relative to the card's repo) as `spec_file`,
    # not just the text it read — so a later SHIP can self-file the goal doc todo/→archive/.
    if args.spec_file is not None:
        payload["spec_file"] = args.spec_file
    card = _mutate("/api/train/card", payload)
    slug = card.get("slug", "?")
    # --repo parity (BAKER→TRAIN M1): the create route takes only title/spec, so set the
    # 📁 repo path with a follow-up update — the SERVER tilde-canonicalizes + validates it
    # (folder-create policy stays server-side; the CLI only passes the path through).
    if args.repo is not None:
        card = _mutate(f"/api/train/card/{slug}/update", {"repo_path": args.repo})
    print(f"added {slug}  [{card.get('status','')}]  {card.get('title','')}")
    if args.repo is not None:
        print(f"  📁 repo:  {card.get('repo_path') or '(cleared)'}")
    return 0


def cmd_spec(args) -> int:
    spec = _read_spec(args, required=True)
    payload = {"spec": spec}
    if args.spec_file is not None:
        payload["spec_file"] = args.spec_file
    card = _mutate(f"/api/train/card/{args.slug}/update", payload)
    print(f"spec updated for {card.get('slug', args.slug)} ({len(spec)} chars)")
    return 0


def cmd_short(args) -> int:
    # 🏷 the label a card wears in the rail yard's narrow lane cards; "" clears it (the board
    # then shows the full title). The server enforces the length cap and says so.
    card = _mutate(f"/api/train/card/{args.slug}/update", {"short_title": args.text})
    print(f"short name for {card.get('slug', args.slug)}: "
          f"{card.get('short_title') or '(cleared — the board shows the title)'}")
    return 0


def cmd_loadout(args) -> int:
    has_lo = bool(args.assignments)
    has_track = args.track is not None
    has_repo = args.repo is not None
    has_switch = args.switch_after is not None
    if not (has_lo or has_track or has_repo or has_switch):
        _die("nothing to change — pass e.g. SU=claude:opus:high, --track none|1..8, "
             "--switch-after 1..5|default, or --repo ~/…")
    card = _find_card(args.slug)
    payload: dict = {}
    if has_lo:
        # Start from the CURRENT full loadout so unspecified roles/fields survive — the
        # server rebuilds any role we OMIT from defaults, so we must resend all three.
        current = card.get("loadout") or {}
        loadout = {k: dict(current.get(k) or {}) for k in ROLE_KEYS}
        # an optional seat (CO2) rides along only when it is set — resent, or it would clear
        for k in OPTIONAL_ROLE_KEYS:
            if current.get(k):
                loadout[k] = dict(current[k])
        for tok in args.assignments:
            role, fields = _parse_assignment(tok)
            if fields is None:
                loadout[role] = None                 # CO2=none — the seat is cleared
            else:
                loadout[role] = {**(loadout.get(role) or {}), **fields}
        payload["loadout"] = loadout
    # Only send the keys the user actually asked to change — sending a key at all
    # unseals the card, so a bare --track must NOT resend loadout/repo (and vice versa).
    if has_track:
        payload["track"] = _parse_track(args.track)
    if has_switch:
        payload["coder_switch_after"] = _parse_switch_after(args.switch_after)
    if has_repo:
        payload["repo_path"] = args.repo
    body = _mutate_body(f"/api/train/card/{args.slug}/update", payload)
    card = body.get("card", {}) or {}
    print(f"loadout set for {card.get('slug', args.slug)}:")
    print(f"  {_loadout_line(card)}")
    _print_warnings(body)
    if has_track:
        print(f"  🎫 track: {_track_str(card)}")
    if has_switch:
        print(f"  CO2 takes over after {_switch_str(card)}")
    if has_repo:
        print(f"  📁 repo:  {card.get('repo_path') or '(cleared)'}")
    print("  (a loadout/track/repo edit unseals — trainctl seal before on_rails)")
    return 0


def cmd_seal(args) -> int:
    body = _mutate_body(f"/api/train/card/{args.slug}/update", {"sealed": True})
    card = body.get("card", {}) or {}
    print(f"sealed {card.get('slug', args.slug)}")
    _print_warnings(body)                       # ⚠ e.g. CO2 = AU's agent:model — sealed anyway
    return 0


def cmd_unseal(args) -> int:
    card = _mutate(f"/api/train/card/{args.slug}/update", {"sealed": False})
    print(f"unsealed {card.get('slug', args.slug)}")
    return 0


def cmd_move(args) -> int:
    status = args.status
    if status in ENGINE_OWNED:
        _die("engine-owned transition (T2)")
    payload: dict = {"status": status}
    if args.lane is not None:
        if status != "on_rails":
            _die("--lane only applies to a move to on_rails")
        payload["lane"] = args.lane
    r = _post(f"/api/train/card/{args.slug}/move", payload)
    if r.status_code != 200:
        _die(_err_text(r))
    body = r.json()
    if not isinstance(body, dict) or not body.get("ok"):
        _die(_err_text(r))
    card = body.get("card", {}) or {}
    tail = " (sealed)" if card.get("sealed") else ""
    lane = f" · lane {card.get('lane') or 1}" if card.get("status") == "on_rails" else ""
    print(f"moved {card.get('slug', args.slug)} → {card.get('status', status)}{lane}{tail}")
    if body.get("note"):
        print(f"  {body['note']}")
    return 0


def cmd_lanes(args) -> int:
    if args.count is None:
        d = _state()
        board = d.get("board") or {}
        print(f"lanes: {board.get('lanes') or 1} (the engine supports {d.get('lanes_supported') or 1})")
        return 0
    r = _post("/api/train/lanes", {"lanes": args.count})
    if r.status_code != 200:
        _die(_err_text(r))
    body = r.json()
    if not isinstance(body, dict) or not body.get("ok"):
        _die(_err_text(r))
    print(f"lanes: {body.get('previous')} → {body.get('lanes')}")
    for m in body.get("moved") or []:
        print(f"  {m.get('slug')} → lane {m.get('lane')}")
    return 0


def cmd_delete(args) -> int:
    if not args.yes:
        _die("refusing to delete without --yes")
    res = _mutate(f"/api/train/card/{args.slug}/delete")
    if not res.get("deleted"):
        _die(f"no card deleted: {args.slug} (already gone?)")
    print(f"deleted {res.get('slug', args.slug)}")
    return 0


def cmd_stop(args) -> int:
    """⏹ The same stop as the page: ``--lane N`` stops ONLY that lane's train (the ⓘ popover's
    "Stop this train"); ``--all`` stops every lane's (the top bar's ⏹ STOP) — the run is halted,
    its card goes ⛔, its panes are told to stop (left alive). ``--card SLUG`` is the ⛔ card's
    "Stop & clear run": halts its run if alive, else ends it; frees its lane's lock and CLOSES its
    panes. Every stop disarms AUTO-FEED for the whole board."""
    if not args.yes:
        _die("refusing to stop without --yes")
    picked = [x for x in (args.lane is not None, args.all, bool(args.card)) if x]
    if len(picked) != 1:
        _die("say which: --lane N (one lane's train), --all (every lane's) or --card SLUG "
             "(stop & clear that card's run)")
    payload = ({"lane": args.lane} if args.lane is not None
               else {"card": args.card} if args.card else {})
    r = _post("/api/train/stop", payload)
    if r.status_code != 200:
        _die(_err_text(r))
    body = r.json()
    if not isinstance(body, dict) or not body.get("ok"):
        _die(_err_text(r))
    for s in body.get("stopped") or []:
        print(f"stopped lane {s.get('lane')}: run {s.get('run_id')} · {s.get('card') or '—'}")
    print(body.get("note") or "")
    return 0


def cmd_rule(args) -> int:
    """The operator's ruling on a card's last run — appends exactly one ``OPERATOR RULING``
    entry (role ``operator``). A HELD run resumes by itself, to the role its HOLD named; an
    ended blocked run keeps it for ``trainctl resume``."""
    text = " ".join(args.text).strip()
    if not text:
        _die("say what the operator decided: trainctl rule <slug> \"<ruling>\"")
    r = _post(f"/api/train/rule/{args.slug}", {"text": text})
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or not isinstance(body, dict) or not body.get("ok"):
        _die(_err_text(r))
    print(f"logged in run {body.get('run_id')}: {body.get('entry')}")
    print(body.get("next") or "")
    return 0


def cmd_switch_coder(args) -> int:
    """The operator switches a card's live run to its SECOND CODER (CO2) — appends exactly one
    ``CODER SWITCH: <reason>`` entry (role ``operator``). Refused when the run has no CO2, has
    already switched, or is over. The engine routes every coder step to CO2 from then on."""
    reason = " ".join(args.reason).strip()
    if not reason:
        _die('say why: trainctl switch-coder <slug> "<reason>"')
    r = _post(f"/api/train/switch-coder/{args.slug}", {"reason": reason})
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or not isinstance(body, dict) or not body.get("ok"):
        _die(_err_text(r))
    print(f"logged in run {body.get('run_id')}: {body.get('entry')}")
    print(body.get("next") or "")
    return 0


def cmd_resume(args) -> int:
    """Continue a card's ENDED blocked run on its own worktree + branch, from the newest verdict
    / ruling in its log. A card that is not resumable gets the refusing rule, exit 1."""
    r = _post(f"/api/train/resume/{args.slug}", {})
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or not isinstance(body, dict) or not body.get("ok"):
        _die(_err_text(r))
    print(f"resumed run {body.get('run_id')} on lane {body.get('lane')} at the "
          f"{body.get('role')} — from {body.get('from')}")
    return 0


# ---- settings (board-level toggles) ------------------------------------------
#: CLI key (hyphenated) → the API's JSON field (underscored). ``autoclose-delay`` and
#: ``coder-switch-after`` are numeric and handled separately (not bools).
_SETTINGS_BOOL_KEYS = {
    "autofeed": "autofeed",
    "merge-on-pass": "merge_on_pass",
    "push-on-merge": "push_on_merge",
    "autoclose-panes": "autoclose_panes",
}
_SETTINGS_DELAY_KEY = "autoclose-delay"
_SETTINGS_CODER_SWITCH_KEY = "coder-switch-after"

#: "Show, don't surprise" — arming either of these changes what happens to a card the
#: operator can no longer stop by just NOT clicking a button. Printed only when the new
#: value is ON (flipping OFF needs no warning).
_SETTINGS_ARM_WARNINGS = {
    "autofeed": "warning: AUTO-FEED is now ON — sealed cards placed on the rails will "
                "depart automatically.",
    "push-on-merge": "warning: PUSH ON MERGE is now ON — while merge-on-pass is also on, a "
                     "PASSed run will auto-push the merge to origin (the branch the card's repo "
                     "is on, usually main) and restart the live service.",
}

_TRUEISH = {"on", "true", "1"}
_FALSEISH = {"off", "false", "0"}


def _parse_bool_toggle(raw: str) -> bool:
    v = raw.strip().lower()
    if v in _TRUEISH:
        return True
    if v in _FALSEISH:
        return False
    _die(f"bad value {raw!r} — expected on/off/true/false/1/0")


def _settings_state() -> dict:
    d = _get("/api/train/settings")
    if not d.get("ok"):
        _die(d.get("error", "settings unavailable"))
    return d


def _save_settings(payload: dict) -> dict:
    r = _post("/api/train/settings", payload)
    if r.status_code != 200:
        _die(_err_text(r))
    body = r.json()
    if not isinstance(body, dict) or not body.get("ok"):
        _die(_err_text(r))
    return body


def _print_settings(d: dict) -> None:
    print(f"autofeed:                 {'on' if d.get('autofeed') else 'off'}")
    print(f"merge_on_pass:            {'on' if d.get('merge_on_pass') else 'off'}")
    push = "off"
    if d.get("push_on_merge"):
        push = "on" if d.get("merge_on_pass") else "on (does nothing: merge_on_pass is off)"
    print(f"push_on_merge:            {push}")
    print(f"autoclose_panes:          {'on' if d.get('autoclose_panes') else 'off'}")
    print(f"autoclose_delay_minutes:  {d.get('autoclose_delay_minutes')}")
    print(f"coder_switch_after:       {d.get('coder_switch_after')}")


def cmd_settings(args) -> int:
    if args.key is None:
        if args.value is not None:
            _die("a value needs a key — e.g. 'trainctl settings autofeed on' "
                 "(bare 'trainctl settings' just reads)")
        _print_settings(_settings_state())
        return 0
    if args.value is None:
        _die(f"missing value for {args.key} — e.g. 'trainctl settings {args.key} "
             f"{'30' if args.key == _SETTINGS_DELAY_KEY else '2' if args.key == _SETTINGS_CODER_SWITCH_KEY else 'on'}'")

    if args.key == _SETTINGS_DELAY_KEY:
        try:
            minutes = int(args.value)
        except ValueError:
            try:
                minutes = float(args.value)
            except ValueError:
                _die(f"bad value {args.value!r} for autoclose-delay — expected a number "
                     "of minutes")
        saved = _save_settings({"autoclose_delay_minutes": minutes})
        print(f"autoclose_delay_minutes: {saved.get('autoclose_delay_minutes')}")
        return 0

    if args.key == _SETTINGS_CODER_SWITCH_KEY:
        try:
            rounds = int(args.value)
        except ValueError:
            _die(f"bad value {args.value!r} for {args.key} — expected a whole number from 1 to 5")
        saved = _save_settings({"coder_switch_after": rounds})
        print(f"coder_switch_after: {saved.get('coder_switch_after')}")
        return 0

    api_key = _SETTINGS_BOOL_KEYS[args.key]
    value = _parse_bool_toggle(args.value)
    saved = _save_settings({api_key: value})
    new_value = bool(saved.get(api_key))
    print(f"{api_key}: {'on' if new_value else 'off'}")
    if new_value and args.key in _SETTINGS_ARM_WARNINGS:
        print(_SETTINGS_ARM_WARNINGS[args.key])
    return 0


# ---- parser -----------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="trainctl",
        description="Drive the /train board from the shell — a thin HTTP client to the "
                    "running observatory's /api/train/* (the SAME surface the page uses).")
    sub = p.add_subparsers(dest="cmd", required=True)

    ls = sub.add_parser("list", help="board summary (per column: slug · title · sealed? · loadout)")
    ls.add_argument("--json", action="store_true", help="dump the cards array as JSON")
    ls.set_defaults(func=cmd_list)

    sh = sub.add_parser("show", help="one card in full (spec, loadout, status, sealed)")
    sh.add_argument("slug", help="card slug")
    sh.add_argument("--json", action="store_true", help="dump the card as JSON")
    sh.set_defaults(func=cmd_show)

    ad = sub.add_parser("add", help="mint a new DESIGNING card")
    ad.add_argument("--title", required=True, help="card title (one line)")
    g = ad.add_mutually_exclusive_group()
    g.add_argument("--spec", help='spec text inline')
    g.add_argument(
        "--spec-file",
        help="read spec text from a file (e.g. spec.md) — its path (relative to the card's "
             "repo) is ALSO recorded as `spec_file` so a SHIP can self-file it todo/→archive/")
    ad.add_argument(
        "--repo", metavar="PATH",
        help="📁 repo path (~/… tilde-canonical; the server normalises any form). The "
             "seal needs a real folder, but add does not create it — DESIGNING is words-only.")
    ad.set_defaults(func=cmd_add)

    sp = sub.add_parser("spec", help="replace a card's spec text")
    sp.add_argument("slug", help="card slug")
    gsp = sp.add_mutually_exclusive_group(required=True)
    gsp.add_argument("--spec", help="spec text inline")
    gsp.add_argument(
        "--spec-file",
        help="read spec text from a file — its path (relative to the card's repo) is ALSO "
             "recorded as `spec_file` so a SHIP can self-file it todo/→archive/")
    sp.set_defaults(func=cmd_spec)

    sn = sub.add_parser(
        "short", help="set a card's short name — its label in the rail yard (\"\" clears it)")
    sn.add_argument("slug", help="card slug")
    sn.add_argument("text", help='e.g. "07b · Archive readers" (max 28 characters)')
    sn.set_defaults(func=cmd_short)

    lo = sub.add_parser(
        "loadout", help="patch a card's loadout (partial — only the given roles/fields change)")
    lo.add_argument("slug", help="card slug")
    lo.add_argument(
        "assignments", nargs="*", metavar="ROLE=agent:model:effort",
        help="e.g. SU=claude:opus:high CO=codex AU=claude::high — omit a colon field to "
             "leave it, use 'auto' to clear a model/effort (agent 'auto' is rejected by "
             "the server). The OPTIONAL second coder: CO2=agent:model:effort sets it, "
             "CO2=none clears it")
    lo.add_argument(
        "--track", metavar="none|1..8",
        help="🎫 dependency lane — 'none' clears, 1..8 sets (server validates the range)")
    lo.add_argument(
        "--switch-after", metavar="1..5|default",
        help="how many times back before this card's CO2 takes over — 'default' follows Settings")
    lo.add_argument(
        "--repo", metavar="PATH",
        help="📁 repo path (~/… tilde-canonical; the server normalises any form and the "
             "seal needs a real folder). Pass '' to clear.")
    lo.set_defaults(func=cmd_loadout)

    se = sub.add_parser("seal", help="seal a card's loadout (required before on_rails)")
    se.add_argument("slug", help="card slug")
    se.set_defaults(func=cmd_seal)

    us = sub.add_parser("unseal", help="unseal a card's loadout")
    us.add_argument("slug", help="card slug")
    us.set_defaults(func=cmd_unseal)

    mv = sub.add_parser("move", help="move a card between pre-departure columns")
    mv.add_argument("slug", help="card slug")
    mv.add_argument(
        "status", metavar="designing|loadout|on_rails",
        help="target column; in_progress/blocked/shipped are engine-owned (T2) and refused")
    mv.add_argument("--lane", type=int, choices=(1, 2, 3), default=None,
                    help="on_rails only: the lane to ride (same 🎫 colour, same lane wins)")
    mv.set_defaults(func=cmd_move)

    la = sub.add_parser("lanes", help="print the board's lane count, or set it (1|2|3)")
    la.add_argument("count", nargs="?", type=int, choices=(1, 2, 3),
                    help="omit to print the current count")
    la.set_defaults(func=cmd_lanes)

    dl = sub.add_parser("delete", help="delete a card (needs --yes)")
    dl.add_argument("slug", help="card slug")
    dl.add_argument("--yes", action="store_true", help="confirm deletion (no interactive prompt)")
    dl.set_defaults(func=cmd_delete)

    so = sub.add_parser("stop", help="stop a train: --lane N (that lane only), --all, or --card SLUG "
                                     "(stop & clear that card's run) — needs --yes; disarms AUTO-FEED")
    so.add_argument("--lane", type=int, choices=(1, 2, 3), default=None,
                    help="stop only this lane's train; the other lanes keep running")
    so.add_argument("--all", action="store_true", help="stop every lane's train")
    so.add_argument("--card", default=None, metavar="SLUG",
                    help="stop & clear that card's run (a ⛔ card too): halt it if alive, free its "
                         "lane's lock, close its panes")
    so.add_argument("--yes", action="store_true", help="confirm the stop (no interactive prompt)")
    so.set_defaults(func=cmd_stop)

    ru = sub.add_parser("rule", help="the operator's ruling on a card's last run: appends ONE "
                                     "'OPERATOR RULING' entry — a HELD run resumes by itself")
    ru.add_argument("slug", help="card slug")
    ru.add_argument("text", nargs="+", help="the ruling (quote it)")
    ru.set_defaults(func=cmd_rule)

    sw = sub.add_parser("switch-coder",
                        help="switch a card's live run to its second coder (CO2): appends ONE "
                             "'CODER SWITCH' entry — once per run, refused without a CO2")
    sw.add_argument("slug", help="card slug")
    sw.add_argument("reason", nargs="+", help="why the run switches coder (quote it)")
    sw.set_defaults(func=cmd_switch_coder)

    rs = sub.add_parser("resume", help="continue a card's ENDED blocked run on its own worktree "
                                       "and branch, from the newest verdict / ruling")
    rs.add_argument("slug", help="card slug")
    rs.set_defaults(func=cmd_resume)

    st = sub.add_parser(
        "settings",
        help="read/flip the board-level toggles (autofeed, merge-on-pass, push-on-merge, "
             "autoclose-panes, autoclose-delay, coder-switch-after) — bare 'settings' just prints them")
    st.add_argument(
        "key", nargs="?",
        choices=list(_SETTINGS_BOOL_KEYS) + [_SETTINGS_DELAY_KEY, _SETTINGS_CODER_SWITCH_KEY],
        help="omit to print all six current values")
    st.add_argument(
        "value", nargs="?",
        help="on/off/true/false/1/0 for the bool toggles; a whole number of minutes for "
             "autoclose-delay; 1 to 5 rounds for coder-switch-after")
    st.set_defaults(func=cmd_settings)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    from common.stdio import utf8_stdio
    utf8_stdio()
    raise SystemExit(main())

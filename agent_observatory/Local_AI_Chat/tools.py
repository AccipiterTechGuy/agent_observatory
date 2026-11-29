"""The local LLM's ALLOWLISTED toolset for the /talk chat loop.

Post-BAKER→TRAIN (M3, the EXCISION): the baker's whole toolset had collapsed to ONE
tool, ``inject_train_card``. The old plan-desk tools (``list_plans`` / ``read_plan`` /
``read_result`` / ``suggest_crew`` / ``launch_crew``) went out with the stamp/plan legacy;
the baker no longer stamps or launches anything. HOLY-READ adds two READ-ONLY tools so
the /talk companion can also answer questions about the board — it still never mutates
anything beyond DESIGNING.

    inject_train_card(title, spec, repo_path)
        -> inject a ✏ DESIGNING card onto /train (the baker's door). All three args are
           REQUIRED; each missing one is a teaching refusal naming the nro.

    list_train_cards()
        -> every card on /train (ANY status — designing/loadout/on_rails/in_progress/
           blocked/shipped), a compact {slug, title, status, track} row per card.

    get_train_card(slug)
        -> one card's full detail (title, status, spec, loadout, track, repo_path) plus
           its latest run's result (status/verdict), so a shipped or blocked card can be
           explained. ``slug`` is REQUIRED.

Nothing else is callable. The dispatcher (:func:`run_tool`) rejects any name not in
:data:`ALLOWED_TOOLS`, so a prompt-injected "call rm_rf" can never resolve to code.

Tool-call convention (documented choice)
----------------------------------------
We do NOT rely on llama.cpp / OpenAI native function-calling: whether it works at
all depends on the loaded GGUF's chat template, and small local models drive it
unreliably. Instead the model emits a tool call as a FENCED JSON block — a
convention any model can follow and that is trivial to parse and to teach with
worked examples:

    ```tool
    {"tool": "inject_train_card", "args": {"title": "...", "spec": "...", "repo_path": "~/x"}}
    ```

:func:`parse_tool_call` is forgiving (accepts ``tool``/``name`` keys, ``args``/
``arguments``/``parameters``; also an untagged JSON block that names an allowlisted
tool) but never mistakes a plain ```` ```json ```` result echo for a tool call.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from common import repo_path as _rp   # the OS-specific path mechanics, shared

__all__ = [
    "ALLOWED_TOOLS",
    "ToolCall",
    "MALFORMED_RETRY_MSG",
    "ROUND_LIMIT_MSG",
    "asks_about_card",
    "looks_like_bake_request",
    "looks_like_listing_question",
    "match_card_from_text",
    "parse_tool_call",
    "run_tool",
    "summarize_result",
    "tool_result_message",
]

#: The ONLY tool names the dispatcher will resolve. Anything else is refused.
#: ``inject_train_card`` is the BAKER→TRAIN door: the baker's cooked plan lands as a
#: ✏ DESIGNING card on /train — see Local_AI_Chat/BAKER_TO_TRAIN_MIGRATION.md.
#: ``list_train_cards`` / ``get_train_card`` (HOLY-READ) are the read-only pair that let
#: the /talk companion answer questions about any card on the board, any status.
ALLOWED_TOOLS = ("inject_train_card", "list_train_cards", "get_train_card")

#: Fenced code block: ``(info_string, body)``. DOTALL so bodies span lines.
_FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)

#: What to feed back when the model emits a tool block that is not valid JSON —
#: teaches the one-shot "re-emit valid JSON" retry.
MALFORMED_RETRY_MSG = (
    "Your last tool call was not valid JSON, so it could not run. Emit ONE fenced "
    "block tagged `tool` containing a single JSON object, for example:\n"
    "```tool\n{\"tool\": \"inject_train_card\", \"args\": {\"title\": \"...\", "
    "\"spec\": \"...\", \"repo_path\": \"~/x\"}}\n```\n"
    "Try again now, with valid JSON."
)

#: Shown to the user if the model loops on tools without ever answering.
ROUND_LIMIT_MSG = (
    "I tried using my tools a few times but couldn't finish. Let's go step by step — "
    "what would you like me to do?"
)

#: Hard cap on the JSON we echo back to the model (keeps small-model context sane).
_MAX_RESULT_CHARS = 4000


@dataclass
class ToolCall:
    """A tool call parsed from a model reply.

    ``malformed`` marks a block that was CLEARLY meant as a tool call (tagged
    ``tool`` or carrying a tool key) but could not be parsed into a runnable call —
    that triggers the corrective retry, not a silent skip.
    """

    name: str | None = None
    args: dict = field(default_factory=dict)
    malformed: bool = False
    reason: str = ""
    raw: str = ""


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

def _extract_name(obj: dict) -> str | None:
    """Pull a tool name out of the several shapes a model might emit."""
    for key in ("tool", "name", "tool_name"):
        v = obj.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    for key in ("tool_call", "function"):
        sub = obj.get(key)
        if isinstance(sub, dict):
            v = sub.get("name")
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _extract_args(obj: dict) -> dict:
    """Pull the args mapping out of the several shapes a model might emit."""
    for key in ("args", "arguments", "parameters", "params", "input"):
        v = obj.get(key)
        if isinstance(v, dict):
            return v
        if isinstance(v, str):
            # some models stringify the args object
            try:
                parsed = json.loads(v)
            except (json.JSONDecodeError, ValueError):
                return {}
            return parsed if isinstance(parsed, dict) else {}
    for key in ("tool_call", "function"):
        sub = obj.get(key)
        if isinstance(sub, dict):
            return _extract_args(sub)
    return {}


#: The same wrapper-key vocabulary :func:`_extract_args` unwraps ONE level of, reused by
#: :func:`_unwrap_args_wrapper` to peel a SECOND, model-introduced layer.
_ARGS_WRAPPER_KEYS = ("args", "arguments", "parameters", "params", "input")


def _unwrap_args_wrapper(args: dict) -> dict:
    """Peel a REDUNDANT single-key args wrapper the model sometimes adds on top of its
    own kwargs (observed live for ``get_train_card``'s native form:
    ``call:get_train_card{"args": {"slug": "x"}}`` instead of the direct
    ``call:get_train_card{"slug": "x"}``) — the tool then saw ``{"args": {"slug": "x"}}``
    with no top-level ``slug`` and refused ``missing_slug`` even though the model named
    the right tool and gave the right value.

    Only unwraps when ``args`` has EXACTLY one key and that key is a known wrapper name
    (``args``/``arguments``/``parameters``/``params``/``input``) whose value is itself a
    dict — a real multi-field call (e.g. ``inject_train_card``'s title/spec/repo_path)
    never has this shape, so a genuine call is never touched.
    """
    if len(args) == 1:
        ((key, value),) = args.items()
        if key in _ARGS_WRAPPER_KEYS and isinstance(value, dict):
            return value
    return args


def parse_tool_call(text: str) -> ToolCall | None:
    """Return the tool call in ``text``, or ``None`` if the reply is plain prose.

    Scans fenced blocks from LAST to FIRST (the model's final intent wins). A block
    is treated as a tool call when it is tagged ``tool`` OR its JSON carries a tool
    key OR it is a JSON object that names an allowlisted tool. A ``tool``-tagged /
    tool-keyed block that will not parse comes back as ``malformed`` (retry), while a
    ``yaml``/``json`` block that is neither tagged nor names a tool is simply skipped.

    When no fenced call is found, also checks for the model's own NATIVE chat-template
    tool-call syntax (F3, :func:`_parse_native_tool_call`) and, failing that, for ANY
    other leaked raw control token in the same broken shape (F3b, :data:`_CONTROL_TOKEN_RE`
    — e.g. a leaked ``<|channel>...<channel|>`` thinking wrapper). Either kind of leak
    comes back ``malformed`` rather than ``None``, so it can NEVER be streamed to the
    user as a "plain answer" — only text with no tool-call shape and no leaked control
    token at all is plain prose.
    """
    if not isinstance(text, str) or not text:
        return None

    for m in reversed(list(_FENCE_RE.finditer(text))):
        info = (m.group(1) or "").strip().lower()
        first_word = info.split()[0] if info.split() else ""
        tool_tagged = first_word in ("tool", "tool_call", "toolcall")
        body = m.group(2).strip()

        parsed: object = None
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            parsed = None

        if not isinstance(parsed, dict):
            if tool_tagged:
                return ToolCall(
                    malformed=True,
                    reason="tool block was not a valid JSON object",
                    raw=body,
                )
            continue  # e.g. a non-JSON fenced block — not a tool call

        has_tool_key = any(k in parsed for k in ("tool", "tool_call", "function", "tool_name"))
        name = _extract_name(parsed)

        if tool_tagged or has_tool_key:
            if not name:
                return ToolCall(
                    malformed=True,
                    reason="tool call is missing a tool name",
                    raw=body,
                )
            return ToolCall(name=name, args=_extract_args(parsed), raw=body)

        # Untagged JSON with no tool key: only a call if it explicitly names a tool.
        if name and name in ALLOWED_TOOLS:
            return ToolCall(name=name, args=_extract_args(parsed), raw=body)

    # No fenced tool call. The loaded GGUF's OWN chat template may speak its NATIVE
    # tool-call syntax instead of the fenced convention this module teaches — llama.cpp
    # does not always strip these control sequences, so they can leak through as literal
    # characters (F3 hardening; see :func:`_parse_native_tool_call`).
    native = _parse_native_tool_call(text)
    if native is not None:
        return native

    # Still no tool call — but a DIFFERENT raw control token may have leaked (observed
    # live: a ``<|channel>thought ... <channel|>`` reasoning/thinking wrapper, not a tool
    # call at all). That must ALSO never reach the user as a "plain answer" — same
    # malformed/retry contract, generalized past tool-call-shaped tokens (F3b hardening;
    # see :data:`_CONTROL_TOKEN_RE`).
    if _CONTROL_TOKEN_RE.search(text):
        return ToolCall(
            malformed=True,
            reason="reply contained a raw model control token and could not be shown",
            raw=text,
        )

    return None


# ---------------------------------------------------------------------------
# F3 — NATIVE tool-call leak hardening
#
# Live testing against the Lab's local model (2026-07-11, the read-tools card) found
# that it very often answers in its OWN native tool-call dialect instead of the fenced
# ```tool convention taught in system_prompt.md, e.g. literally:
#
#     <|tool_call>call:list_train_cards{}<tool_call|>
#
# ``parse_tool_call`` could not see that shape, so ``run_tool_chat`` treated it as a
# plain-prose FINAL ANSWER and streamed the raw special-token text straight to the user
# — the tool never ran. The fix is two-layered, mirroring the fenced path's own
# malformed/retry contract:
#   1. If the native call parses cleanly (name + JSON-ish args), run it — same as a
#      fenced call would.
#   2. If a native marker is present but unparseable, come back ``malformed`` so the
#      SAME corrective retry fires (:data:`MALFORMED_RETRY_MSG`) instead of ever
#      reaching the "plain prose" branch that streams raw text to the user.
# ---------------------------------------------------------------------------

#: Matches the open OR close wrapper of a native tool-call token in ANY dialect a chat
#: template might render it — ``<tool_call>``, ``<|tool_call|>``, ``<|tool_call>``,
#: ``</tool_call>``, ``<tool_call|>``, ``<|/tool_call|>``, … A bare textual mention of
#: "tool_call" (no angle brackets) never matches, so ordinary prose is not affected.
_NATIVE_TOOL_TOKEN_RE = re.compile(r"<\|?/?\s*tool_call\s*\|?>", re.IGNORECASE)

#: A full native call between two such wrappers: either the observed
#: ``call:NAME{args}`` shape, or a bare JSON object naming the tool (the Hermes-style
#: ``{"name": ..., "arguments": {...}}`` dialect some other GGUFs speak). DOTALL so a
#: multi-line args object still matches; the args/json bodies are intentionally
#: non-greedy — none of our tools' arguments nest braces.
_NATIVE_TOOL_CALL_RE = re.compile(
    r"<\|?/?\s*tool_call\s*\|?>\s*"
    r"(?:call:\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?P<args>\{.*?\})?"
    r"|(?P<json>\{.*?\}))\s*"
    r"<\|?/?\s*tool_call\s*\|?>",
    re.IGNORECASE | re.DOTALL,
)


def _parse_native_tool_call(text: str) -> ToolCall | None:
    """The NATIVE-dialect tool call in ``text``, or ``None`` if no native marker
    appears at all (so plain prose that never mentions the token is untouched).

    A marker that IS present but does not resolve to a runnable call — bad JSON, a
    missing name, a lone/unpaired token — comes back ``malformed``: the SAME
    corrective-retry contract a broken fenced block gets, which is what stops a raw
    special-token leak from ever being streamed to the user as a "plain answer".
    """
    if not _NATIVE_TOOL_TOKEN_RE.search(text):
        return None

    m = _NATIVE_TOOL_CALL_RE.search(text)
    if not m:
        return ToolCall(
            malformed=True,
            reason="a native tool-call token appeared but could not be read",
            raw=text,
        )

    if m.group("json") is not None:
        try:
            parsed = json.loads(m.group("json"))
        except (json.JSONDecodeError, ValueError):
            return ToolCall(malformed=True, reason="native tool call JSON was not valid",
                             raw=m.group(0))
        if not isinstance(parsed, dict):
            return ToolCall(malformed=True, reason="native tool call JSON was not an object",
                             raw=m.group(0))
        name = _extract_name(parsed)
        if not name:
            return ToolCall(malformed=True, reason="native tool call is missing a tool name",
                             raw=m.group(0))
        return ToolCall(name=name, args=_unwrap_args_wrapper(_extract_args(parsed)), raw=m.group(0))

    name = m.group("name")
    if not name:
        return ToolCall(malformed=True, reason="native tool call is missing a tool name",
                         raw=m.group(0))
    args_text = (m.group("args") or "{}").strip()
    try:
        args = json.loads(args_text) if args_text else {}
    except (json.JSONDecodeError, ValueError):
        return ToolCall(malformed=True, reason="native tool call args were not valid JSON",
                         raw=m.group(0))
    if not isinstance(args, dict):
        return ToolCall(malformed=True, reason="native tool call args were not a JSON object",
                         raw=m.group(0))

    # Some dialects wrap the REAL call behind a generic word after ``call:`` (observed
    # live: ``call:tool\n{"tool": "list_train_cards", "args": {}}`` — "tool" is a
    # wrapper, not itself callable). When the captured word is not a real tool but the
    # JSON payload names one, resolve the name/args from the payload instead of trusting
    # the bare word — same as the fenced path already does for a ``{"tool": ...}``
    # object, just reached through this dialect's own wrapper layer.
    if name not in ALLOWED_TOOLS:
        inner_name = _extract_name(args)
        if inner_name:
            return ToolCall(name=inner_name,
                             args=_unwrap_args_wrapper(_extract_args(args)), raw=m.group(0))

    # The word after ``call:`` already names a real tool directly. The model can still
    # doubly-wrap ITS kwargs under a single "args"/"arguments" key inside the call body
    # (observed live: ``call:get_train_card{"args": {"slug": "x"}}`` — the tool then saw
    # no top-level ``slug`` and refused ``missing_slug``) — peel that one layer.
    return ToolCall(name=name, args=_unwrap_args_wrapper(args), raw=m.group(0))


# ---------------------------------------------------------------------------
# F3b — generalized control-token leak hardening (beyond ``tool_call``)
#
# Live testing also found a DIFFERENT leaked token that is not a tool call at all: the
# model's own reasoning/"thinking" wrapper bleeding into the visible ``content`` field
# instead of the separate ``reasoning_content`` this loop already handles cleanly (see
# :data:`chat_tools.CompletionResult.thinking`) — observed literally as
# ``<|channel>thought\n<channel|>``. The F3 fix above only recognizes markers spelling
# "tool_call"; this generalizes past that to ANY control token in the same broken,
# asymmetric shape (one side carries a literal ``|`` against the angle bracket) so a
# leak from a token dialect we've never specifically seen also can't reach the user.
# ---------------------------------------------------------------------------

#: A leaked model control token in the SAME broken/asymmetric shape both observed leaks
#: take (``<|channel>``, ``<channel|>``, ``<|tool_call>``, ``<tool_call|>``, …): an angle
#: bracket with a literal ``|`` on one side and a short bare TOKEN-shaped word (letters/
#: digits/underscore/slash only — NO spaces or punctuation) on the other. The word must
#: be token-shaped, not just "anything but angle brackets/pipes" — a re-audit found the
#: looser shape matching ordinary prose like "if count < 10 |> log it" (a spec the
#: companion was summarizing), silently suppressing a good answer. A real control token
#: is always a bare identifier; prose comparisons/arrows carry spaces or punctuation a
#: token never does, so this stays a safe, general leak signature without over-matching.
_CONTROL_TOKEN_RE = re.compile(r"<\|[A-Za-z0-9_/]{1,40}\|?>|<[A-Za-z0-9_/]{1,40}\|>")


# ---------------------------------------------------------------------------
# BAKER→TRAIN — inject_train_card: the baker's door onto the Crew Train
# See Local_AI_Chat/BAKER_TO_TRAIN_MIGRATION.md §"The new tool (S1)".
# ---------------------------------------------------------------------------

class _RepoPathError(ValueError):
    """A ``repo_path`` that cannot be a target repo (raised by the salvaged canonical
    rule below). Its message teaches what to fix."""


# BAKER→TRAIN: the tilde-canonical repo_path rule, SALVAGED from
# ``spec_schema.contract_repo_path`` so this tool stays self-sufficient. Same shapes the
# train store MIRRORS (``train_store._contract_repo_path``): the operator's ``/home/<user>``
# never survives into a stored card — everything under home renders as the portable ``~/…``
# form. PURE shape step: reads only the HOME anchor, never probes the path on disk (the
# mkdir + the seal gate do that).
def _canonical_repo_path(raw: str, *, home: str | None = None) -> str:
    s = str(raw).strip()
    if not s:
        raise _RepoPathError("repo_path is empty")
    home_norm = _rp.home_anchor(home)

    if _rp.is_absolute(s):                      # incl. a Windows drive path (common/repo_path.py)
        resolved = os.path.normpath(s)
        if _rp.same(resolved, home_norm):
            raise _RepoPathError(
                "that's your home directory itself, not a repo — give a subfolder")
        if _rp.under(resolved, home_norm):
            return _rp.tilde(resolved, home_norm)
        return _rp.outside(resolved)  # outside home — nothing personal to hide

    is_tilde, rest = _rp.tilde_rest(s)
    if is_tilde:
        if _rp.is_bare_home(s):
            raise _RepoPathError("'~' is your home directory, not a repo — give a subfolder")
        if rest is None:
            raise _RepoPathError(f"{raw!r}: unsupported '~user' form — use '~/…'")
    else:
        rest = s  # bare relative == home-relative

    resolved = os.path.normpath(os.path.join(home_norm, rest))
    if _rp.same(resolved, home_norm):
        raise _RepoPathError("that resolves to your home directory itself, not a repo")
    if _rp.under(resolved, home_norm):
        return _rp.tilde(resolved, home_norm)
    raise _RepoPathError(f"{raw!r} escapes your home directory via '..' — refused")


def _expand_repo_path(canonical: str, *, home: str | None = None) -> str:
    """Expand a canonical ``~/…`` (or absolute) path to a real absolute path on THIS
    machine — the ONE place ``~`` is expanded (against ``Path.home()``), used only for the
    ``mkdir -p``. Stored cards always keep the portable ``~/…`` form."""
    home_norm = os.path.normpath(home if home is not None else str(Path.home()))
    s = str(canonical).strip()
    if s.startswith("~/"):
        return os.path.normpath(os.path.join(home_norm, s[2:]))
    if s.startswith("/"):
        return os.path.normpath(s)
    return os.path.normpath(os.path.join(home_norm, s))


def _train_http_error(resp: httpx.Response) -> str:
    """The train API's error message for a non-200 — its ``error`` field, else the body."""
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("error"):
            return str(body["error"])
    except Exception:  # noqa: BLE001
        pass
    return (resp.text or f"HTTP {resp.status_code}").strip()[:500]


def _tool_inject_train_card(
    args: dict,
    *,
    base_url: str | None,
    client_factory=None,
) -> dict:
    """Inject a ✏ DESIGNING card onto /train — the baker's door (BAKER→TRAIN).

    THREE required args (``title``/``spec``/``repo_path``); each missing/empty one is a
    teaching REFUSAL naming the nro so the model self-corrects in one turn. ``repo_path``
    is tilde-canonicalized (salvaged rule) and its folder is ``mkdir -p``'d (brand-new-idea
    folders welcome; non-git is fine — the seal gate re-checks existence later). The card
    is posted over the train's OWN HTTP API (``POST /api/train/card`` then the update route
    for ``repo_path``) — NEVER a direct ``train_store`` import (module separation).
    ``client_factory`` (a zero-arg callable returning an ``httpx.Client``) is injected by
    tests; production builds one bound to ``base_url``."""
    out = {"tool": "inject_train_card"}
    title = args.get("title")
    spec = args.get("spec")
    repo_path = args.get("repo_path")

    if not isinstance(title, str) or not title.strip():
        return {**out, "ok": False, "refused": True, "reason": "missing_title",
                "message": ("nro 1 title missing — give a non-empty one-line title (what "
                            "the work is).")}
    if not isinstance(spec, str) or not spec.strip():
        return {**out, "ok": False, "refused": True, "reason": "missing_spec",
                "message": ("nro 2 spec missing — give the card text: the baked plan body "
                            "(what to do + how we'll know it worked).")}
    if not isinstance(repo_path, str) or not repo_path.strip():
        return {**out, "ok": False, "refused": True, "reason": "missing_repo_path",
                "message": ("nro 3 repo_path missing — give ~/… where the work should live "
                            "(a folder; I'll create it if it's new).")}

    try:
        canonical = _canonical_repo_path(repo_path)
    except _RepoPathError as exc:
        return {**out, "ok": False, "refused": True, "reason": "bad_repo_path",
                "message": f"nro 3 repo_path invalid — {exc}"}

    # Brand-new-idea folders welcome: mkdir -p the target (non-git is fine).
    resolved = _expand_repo_path(canonical)
    try:
        Path(resolved).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {**out, "ok": False, "refused": True, "reason": "mkdir_failed",
                "message": f"nro 3 repo_path could not be created ({canonical}): {exc}"}

    if not base_url and client_factory is None:
        return {**out, "ok": False, "error": "the train board URL is not configured"}
    factory = client_factory or (lambda: httpx.Client(base_url=base_url, timeout=30.0))

    # Explicit open/close (not ``with``) so an injected test client is never ENTERED as a
    # context manager — entering a Starlette TestClient would start the app lifespan
    # (background poller + loop_engine), which these HTTP calls must not.
    client = factory()
    try:
        r = client.post("/api/train/card", json={"title": title, "spec": spec})
        if r.status_code != 200:
            # The store's caps/validation speak here (e.g. oversized spec).
            return {**out, "ok": False, "refused": True, "reason": "create_refused",
                    "message": _train_http_error(r)}
        card = (r.json() or {}).get("card") or {}
        slug = card.get("slug")
        if not slug:
            return {**out, "ok": False, "error": "the train board returned no slug"}
        r2 = client.post(f"/api/train/card/{slug}/update",
                         json={"repo_path": canonical})
        if r2.status_code != 200:
            return {**out, "ok": False, "refused": True, "reason": "repo_update_refused",
                    "slug": slug, "message": _train_http_error(r2)}
        card = (r2.json() or {}).get("card") or card
    except httpx.HTTPError as exc:
        return {**out, "ok": False, "error": f"could not reach the train board: {exc}"}
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001 — best-effort cleanup
            pass

    stored_repo = card.get("repo_path") or canonical
    stored_title = card.get("title") or title
    return {
        **out,
        "ok": True,
        "slug": slug,
        "url": "/train",
        "title": stored_title,
        "repo_path": stored_repo,
        "note": "card in DESIGNING — human fits the loadout next",
        "message": (
            f"Added '{stored_title}' to the Crew Train as a DESIGNING card — slug "
            f"`{slug}`, repo {stored_repo}. See it on /train; a human fits the loadout "
            f"(crew + models) next."
        ),
    }


# ---------------------------------------------------------------------------
# HOLY-READ — list_train_cards / get_train_card: read-only board lookups
# ---------------------------------------------------------------------------

#: The spec text can be up to 256 KiB on disk (``train_store.MAX_SPEC_BYTES``) — far
#: more than a small local model's context should carry for one answer. Truncated here
#: (not just by the shared ``_MAX_RESULT_CHARS`` echo cap) so the OTHER fields — status,
#: loadout, latest run — always survive alongside at least the start of the spec.
_MAX_SPEC_ECHO_CHARS = 2000


# ---------------------------------------------------------------------------
# F4 — deterministic per-card detection (loop enforcement support)
#
# Live testing (rework #4/#5) found prompt-only nudging insufficient: even after
# system_prompt.md was made explicit that a card's details must come from
# get_train_card, the model still often answered a "tell me about X" question
# straight from list_train_cards' compact row (title/status only), or dead-ended in
# filler ("let me check...") with no follow-up call. :func:`match_card_from_text` is
# the DETERMINISTIC (no extra model call, no NLU) signal chat_tools.run_tool_chat uses
# to catch that: after a list_train_cards result comes back, check whether the
# person's OWN words plausibly name one of the returned cards. If so, the loop refuses
# to let the turn end until get_train_card has actually been attempted for that card —
# structural enforcement, not a phrasing check, so it does not matter whether the
# model's would-be final answer is vague filler or a confident-but-wrong guess from
# the list row; either way it gets bounced back for a retry.
# ---------------------------------------------------------------------------

#: Words too generic to count toward a card-name match (either near-universal English
#: filler, or Crew Train vocabulary that would otherwise match ANY question about the
#: board). Keeping this tight, not exhaustive, keeps the match conservative — a false
#: NEGATIVE just falls back to today's prompt-only behavior; a false POSITIVE only
#: costs one extra (harmless, read-only) get_train_card call.
_CARD_MATCH_STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "on", "in", "at", "to", "for",
    "of", "and", "or", "about", "me", "my", "tell", "what", "s", "why", "how",
    "card", "train", "status", "stuck", "blocked", "shipped", "progress", "with",
    "it", "its", "that", "this", "please", "could", "can", "you", "your",
})

_CARD_MATCH_WORD_RE = re.compile(r"[a-z0-9]+")


def _significant_words(text: str) -> set:
    return {w for w in _CARD_MATCH_WORD_RE.findall((text or "").lower())
            if w not in _CARD_MATCH_STOPWORDS}


#: A request to see the WHOLE board ("what's on the train?", "list the cards"). Narrow on
#: purpose: it must never swallow the baker's own "put this on the train" (no interrogative
#: / list verb), and it is only ever consulted when no specific card matched. Used by
#: chat_tools.run_tool_chat to deliver the card list deterministically — the same
#: round-budget-independence the matched-card pre-fetch gives the per-card question.
_LISTING_QUESTION_RE = re.compile(
    r"("
    r"what(?:'?s| is| are)?[^.?!]{0,40}\bon the (?:train|board)\b"
    r"|(?:list|show)(?: me)?[^.?!]{0,20}\bcards?\b"
    r"|\b(?:how many|which|what) cards\b"
    r"|\banything on the (?:train|board)\b"
    r")",
    re.IGNORECASE,
)


def looks_like_listing_question(user_text: str) -> bool:
    """True when the person is asking to see the WHOLE board, not one specific card."""
    return bool(_LISTING_QUESTION_RE.search(user_text or ""))


#: A request to CREATE something — the baker's own flow, and the /talk companion's primary
#: purpose. This is the guard that keeps a NAME COLLISION from hijacking a bake into a
#: lookup: "make a card for dark mode for the log viewer" overlaps an existing card titled
#: "Dark mode for the log viewer" word-for-word, so :func:`match_card_from_text` matches it
#: — but the person is proposing NEW work, not asking about the old card, and must reach
#: ``inject_train_card``. Re-baking a similar idea is an ordinary thing to say on /talk.
_BAKE_INTENT_RE = re.compile(
    r"("
    r"\b(make|create|add|build|bake|draft|start|open|file|set up|spin up)\b"
    r"[^.?!]{0,30}\b(card|ticket|task|idea|spec)\b"
    r"|\b(new|another) (card|ticket|task|idea|spec)\b"
    r"|\bput\b[^.?!]{0,60}\bon the (train|board)\b"
    r"|\badd\b[^.?!]{0,60}\bto the (train|board)\b"
    r")",
    re.IGNORECASE,
)

#: The shapes of ASKING ABOUT an existing card (as opposed to merely mentioning its words).
_CARD_QUESTION_RE = re.compile(
    r"("
    r"\btell me (about|more)\b"
    r"|\bwhat about\b"
    r"|\bwhat happened\b"
    r"|\bwhat(?:'?s| is| was| are)?\b[^.?!]{0,40}"
    r"\b(status|going on|happening|up with|blocking|holding)\b"
    r"|\bwhy (is|was|did|does|are|isn'?t|hasn'?t|can'?t)\b"
    r"|\bhow (is|was|did|does|are|'?s)\b"
    r"|\bstatus of\b"
    r"|\bany (update|news|progress)\b"
    r"|\b(explain|describe|summari[sz]e)\b"
    r"|\b(look up|check on|catch me up)\b"
    r"|\?"
    r")",
    re.IGNORECASE,
)


def looks_like_bake_request(user_text: str) -> bool:
    """True when the person is asking to CREATE a card, not asking about an existing one."""
    return bool(_BAKE_INTENT_RE.search(user_text or ""))


def asks_about_card(user_text: str, card_title: str = "") -> bool:
    """True when ``user_text`` is ASKING ABOUT an existing card, not proposing a new one.

    A word-overlap match with a card's title is NOT on its own enough to arm a lookup —
    a bake request whose wording collides with an existing title ("make a card for dark
    mode for the log viewer") must still reach ``inject_train_card``. So a match only
    counts as a question when the person is not asking to create something AND either
    phrases it as a question/request-for-info, or types little more than the card's own
    name (a bare "dark mode for the log viewer" is plainly a reference to that card).
    """
    if looks_like_bake_request(user_text):
        return False
    if _CARD_QUESTION_RE.search(user_text or ""):
        return True
    # A bare mention: nothing in the message beyond the card's own name.
    return not (_significant_words(user_text) - _significant_words(card_title))


def match_card_from_text(user_text: str, cards) -> str | None:
    """Best-effort, DETERMINISTIC guess at which card (if any) ``user_text`` names, from
    the compact ``{slug, title, status, track}`` rows a ``list_train_cards`` result
    carries. Returns the matched ``slug``, or ``None`` if nothing looks named.

    A slug appearing verbatim anywhere in the text is a certain match. Otherwise a
    title counts as named when a strong majority (>=60%, at least 2 words) of its
    significant words (stopwords stripped) also appear in the text — a short/generic
    title, or a question with no significant words at all (e.g. "what's on the
    train?"), never matches, so a general listing question is never mistaken for a
    per-card one.
    """
    if not isinstance(cards, list) or not cards:
        return None
    text_lower = (user_text or "").lower()
    text_words = _significant_words(user_text)
    if not text_words:
        return None
    best_slug = None
    best_score = 0.0
    for card in cards:
        if not isinstance(card, dict):
            continue
        slug = card.get("slug")
        if isinstance(slug, str) and slug and slug.lower() in text_lower:
            return slug
        title_words = _significant_words(card.get("title") or "")
        if len(title_words) < 2:
            continue
        overlap = len(title_words & text_words)
        if overlap < 2:
            continue
        score = overlap / len(title_words)
        if score >= 0.6 and score > best_score:
            best_score = score
            best_slug = slug
    return best_slug


def _open_train_client(*, base_url: str | None, client_factory=None):
    """Build (or fail cleanly on) the loopback client the read tools share with
    ``inject_train_card`` — same "not configured" contract, same explicit open/close."""
    if not base_url and client_factory is None:
        return None, "the train board URL is not configured"
    factory = client_factory or (lambda: httpx.Client(base_url=base_url, timeout=30.0))
    return factory(), None


def _tool_list_train_cards(
    args: dict,
    *,
    base_url: str | None,
    client_factory=None,
) -> dict:
    """List EVERY card on /train, any status — a compact row per card (no spec text;
    that is what ``get_train_card`` is for). Takes no required args."""
    out = {"tool": "list_train_cards"}
    client, err = _open_train_client(base_url=base_url, client_factory=client_factory)
    if client is None:
        return {**out, "ok": False, "error": err}
    try:
        r = client.get("/api/train/state")
        if r.status_code != 200:
            return {**out, "ok": False, "error": _train_http_error(r)}
        data = r.json() or {}
    except httpx.HTTPError as exc:
        return {**out, "ok": False, "error": f"could not reach the train board: {exc}"}
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001 — best-effort cleanup
            pass

    raw_cards = data.get("cards") if isinstance(data.get("cards"), list) else []
    cards = [
        {"slug": c.get("slug"), "title": c.get("title"), "status": c.get("status"),
         "track": c.get("track")}
        for c in raw_cards if isinstance(c, dict)
    ]
    message = (
        f"{len(cards)} card(s) on the train."
        if cards else "The train board is empty — no cards yet."
    )
    # A model that just listed cards to find a slug (or because the person asked "what's
    # on the train?") tends to keep answering from THIS row alone once the person then
    # asks about one specific card — this row has no spec and no run result, so that
    # answer is always a guess. The reminder rides along with the result itself, right
    # where the model decides what to do next (live testing: system_prompt.md's rule
    # alone was not enough — the model needs it in front of it at decision time too).
    note = ("This list has ONLY slug/title/status — no spec, no run result. If the "
            "person asks about ONE specific card, call get_train_card with its slug "
            "before answering; never answer a card's details from this list alone.")
    return {**out, "ok": True, "count": len(cards), "cards": cards, "message": message,
            "note": note}


def _tool_get_train_card(
    args: dict,
    *,
    base_url: str | None,
    client_factory=None,
) -> dict:
    """One card's full detail (any status) plus its latest run's result, so a shipped or
    blocked card can be explained. ``slug`` is REQUIRED — a missing/empty one is a
    teaching refusal (call ``list_train_cards`` first if the slug is not known)."""
    out = {"tool": "get_train_card"}
    slug = args.get("slug")
    if not isinstance(slug, str) or not slug.strip():
        return {**out, "ok": False, "refused": True, "reason": "missing_slug",
                "message": ("slug missing — which card? call list_train_cards first if "
                            "you don't know its slug, then try again with it.")}
    slug = slug.strip()

    client, err = _open_train_client(base_url=base_url, client_factory=client_factory)
    if client is None:
        return {**out, "ok": False, "error": err}
    try:
        r = client.get(f"/api/train/card/{slug}")
        if r.status_code == 404:
            return {**out, "ok": False, "refused": True, "reason": "not_found",
                    "message": f"no card with slug '{slug}' on the train."}
        if r.status_code != 200:
            return {**out, "ok": False, "error": _train_http_error(r)}
        data = r.json() or {}
    except httpx.HTTPError as exc:
        return {**out, "ok": False, "error": f"could not reach the train board: {exc}"}
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001 — best-effort cleanup
            pass

    card = data.get("card") if isinstance(data.get("card"), dict) else {}
    spec = card.get("spec") if isinstance(card.get("spec"), str) else ""
    truncated = len(spec) > _MAX_SPEC_ECHO_CHARS
    if truncated:
        spec = spec[:_MAX_SPEC_ECHO_CHARS] + " …(truncated)"

    latest_run = data.get("latest_run") if isinstance(data.get("latest_run"), dict) else None
    run_summary = None
    if latest_run:
        verdict_tail = latest_run.get("verdict_tail")
        run_summary = {
            "run_id": latest_run.get("run_id"),
            "status": latest_run.get("status"),
            "terminal_state": latest_run.get("terminal_state"),
            "verdict": (verdict_tail or {}).get("text") if isinstance(verdict_tail, dict) else None,
        }

    return {
        **out,
        "ok": True,
        "slug": card.get("slug", slug),
        "title": card.get("title"),
        "status": card.get("status"),
        "spec": spec,
        "spec_truncated": truncated,
        "loadout": card.get("loadout"),
        "track": card.get("track"),
        "repo_path": card.get("repo_path"),
        "sealed": card.get("sealed"),
        "verdict": card.get("verdict"),
        "merge_hash": card.get("merge_hash"),
        "crew_id": card.get("crew_id"),
        "latest_run": run_summary,
    }


def run_tool(
    call: ToolCall,
    *,
    train_base_url: str | None = None,
    train_client_factory=None,
) -> dict:
    """Dispatch an allowlisted tool call to its primitive and return a JSON-able dict.

    Unknown names are refused here (defence in depth over the parser). All three tools
    are loopback HTTP doors to /train; ``train_base_url``/``train_client_factory`` bind
    that door (the app binds the base URL; tests inject a factory).
    """
    name = (call.name or "").strip()
    args = call.args if isinstance(call.args, dict) else {}

    if name not in ALLOWED_TOOLS:
        return {"tool": name or "?", "ok": False,
                "error": f"unknown tool {name!r}. I can only use: {', '.join(ALLOWED_TOOLS)}."}

    if name == "inject_train_card":
        return _tool_inject_train_card(
            args, base_url=train_base_url, client_factory=train_client_factory)
    if name == "list_train_cards":
        return _tool_list_train_cards(
            args, base_url=train_base_url, client_factory=train_client_factory)
    return _tool_get_train_card(
        args, base_url=train_base_url, client_factory=train_client_factory)


# ---------------------------------------------------------------------------
# result formatting (for the UI status line + the feed-back message)
# ---------------------------------------------------------------------------

def summarize_result(name: str, result: dict) -> str:
    """A short one-liner for the /talk status chip (not shown to the model)."""
    if not result.get("ok"):
        if result.get("refused"):
            return f"refused: {result.get('reason', 'no')}"
        return f"error: {result.get('error', 'failed')}"
    if name == "inject_train_card":
        return f"card {result.get('slug', '?')} → DESIGNING"
    if name == "list_train_cards":
        return f"{result.get('count', 0)} card(s) listed"
    if name == "get_train_card":
        return f"card {result.get('slug', '?')} details"
    return "ok"


def tool_result_message(name: str, result: dict) -> str:
    """The ``user``-role message we append so the model can explain the result.

    A clearly-labelled JSON block plus a plain instruction to answer in kind
    language. Truncated so a big result never blows the model's context.

    HARDENING (F2): the whole result is NESTED under ``data`` so the echoed object's
    TOP level carries none of the keys ``parse_tool_call`` keys off
    (``tool``/``tool_call``/``function``/``tool_name``/``name``). So even if a small
    model parrots this block back verbatim it will NOT re-parse as a fresh tool call.
    It is an OBSERVATION.
    """
    echoed = {
        "observation_from": name,
        "data": {k: v for k, v in result.items() if k != "tool"},
    }
    blob = json.dumps(echoed, ensure_ascii=False, default=str)
    if len(blob) > _MAX_RESULT_CHARS:
        blob = blob[:_MAX_RESULT_CHARS] + " …(truncated)"
    return (
        f"TOOL RESULT — {name} (an observation, not a tool call):\n"
        f"```json\n{blob}\n```\n"
        "Now reply to the person in plain, kind language based on this result. "
        "Do NOT show the JSON or emit another tool call unless you still need one."
    )

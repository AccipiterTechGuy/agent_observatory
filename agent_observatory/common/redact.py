"""redact.py — credential-shaped values out of anything the pop-up guard persists or logs.

SAFETY (card 2026-11-28, audits #1 and #2, medium). A saved pane screen is whatever the pane
showed: an environment dump, a config file, a 401 echoing its bearer token, a password a person
typed. Before the pop-up log writes a screen or any of its fields, and before the send funnel logs
a diagnostic, the text goes through :func:`redact`: every credential-shaped VALUE becomes
``[redacted]`` (the NAMES stay, so the evidence still says what was there).

Shapes, never a list of known keys — over-redacting a word on a saved screen costs nothing, a key
on disk costs a key:

* an ENVIRONMENT line — ``NAME=value`` at the start of a line (``export`` / ``declare -x`` /
  ``setenv`` too): the whole value, whatever the name (the card: never write environment values);
* ``name=value`` / ``name: value`` / ``"name": "value"`` whose NAME says key, token, secret,
  password, passphrase, pin, auth, credential, session, cookie or private key — ANY length, and a
  QUOTED value to its closing quote, spaces and all;
* bearer / basic credentials, passwords inside URLs, secret query parameters;
* known token shapes (``sk-…``, ``ghp_…``, ``github_pat_…``, ``xox…``, ``AKIA…``, ``AIza…``,
  ``glpat-…``, ``hf_…``, ``npm_…``, JWTs) and private-key blocks;
* a WRAPPED value: a line that only continues a value redacted at the end of the line above
  (one unbroken run of token characters of ANY length, its closing quote after it) is redacted
  too; and a QUOTED value that opens on a row and does not close on it — an environment line's,
  or a secret-named one's — goes on being redacted on the following rows, spaces and all, up to
  its closing quote (audit rework #10);
* FRAMED rows (audit rework #9): an environment line and a wrapped value's continuation are read
  INSIDE a row's frame — a box's side rules, a table's pipes, a CLI's gutter or prompt glyph —
  and the frame is kept.

ROWS ARE KEPT: the result has exactly as many lines as the input (a key block's rows are each
redacted, never folded), so a caller can redact a WHOLE screen — with the context a wrapped value
needs — and then cut its evidence out of the redacted copy at the raw rows' positions.

Pure: no I/O.
"""
from __future__ import annotations

import re

REDACTED = "[redacted]"

_PEM_RE = re.compile(r"(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)(.*?)(-----END [A-Z0-9 ]*PRIVATE "
                     r"KEY-----|\Z)", re.S)
#: An environment assignment at the start of a line (an ``env`` / ``set`` / ``export`` dump), any
#: case — and csh's ``setenv NAME value`` (no ``=``).
_ENV_LINE_RE = re.compile(
    r"^(\s*(?:export\s+|declare\s+-x\s+|setenv\s+|set\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*)(.+)$",
    re.M)
_SETENV_RE = re.compile(r"^(\s*setenv\s+[A-Za-z_][A-Za-z0-9_]*\s+)(\S.*)$", re.M)
_SECRET_NAME = (r"[A-Za-z0-9_.\-]*(?:api[_-]?key|access[_-]?key|secret|token|passw(?:or)?d|passwd|"
                r"passphrase|\bpwd|\bpin\b|credential|auth(?:orization)?|private[_-]?key|session|"
                r"cookie|client[_-]?id)[A-Za-z0-9_.\-]*")
#: ``NAME`` (optionally quoted) then ``:`` / ``=`` then a QUOTED value (to its closing quote) or
#: a bare one (to the next space / delimiter) — of any length.
_ASSIGN_RE = re.compile(
    r"(?i)(\b" + _SECRET_NAME + r"[\"']?\s*[:=]\s*)"
    r"(\"(?:\\.|[^\"\\\n])*\"?|'(?:\\.|[^'\\\n])*'?|[^\s\"',;}]+)")
_TOKEN_RES = (
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}|\bgithub_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{8,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"\b(?:glpat|hf|npm)[_-][A-Za-z0-9_\-]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}"),
)
#: ``Bearer <cred>`` / ``Basic <cred>`` — whatever follows is the credential, letters only or not;
#: ``token <cred>`` only when it holds a digit (prose: "token budget" stays as it is).
_BEARER_RE = re.compile(r"(?i)(\b(?:bearer|basic)\s+)([A-Za-z0-9._~+/=\-]{4,})")
_TOKEN_WORD_RE = re.compile(r"(?i)(\btoken\s+)(?=[A-Za-z._~+/=\-]*\d)([A-Za-z0-9._~+/=\-]{6,})")
_URL_CRED_RE = re.compile(r"(\b[a-z][a-z0-9+.\-]*://[^\s/:@]+:)([^\s/@]+)(@)", re.I)
_QUERY_RE = re.compile(r"(?i)([?&](?:access_token|refresh_token|id_token|token|key|api_key|apikey|"
                       r"secret|client_secret|password|code|code_verifier|sig|signature)=)"
                       r"([^&\s\"'#]+)")
#: A line that is nothing but the rest of a wrapped value — its closing quote (and a trailing
#: comma / semicolon) may follow it. ANY length (audit rework #10: a value's last four
#: characters wrapped onto a row of their own were kept).
_CONTINUATION_RE = re.compile(r"^(\s*)([A-Za-z0-9_\-+/=.~]+)([\"'`]?[,;]?)\s*$")
#: An assignment whose value is QUOTED: ``NAME="…`` / ``NAME: '…`` (``export`` / ``declare -x`` /
#: ``set`` before an environment name) — group 2 the name, group 3 the opening quote.
_QUOTED_ASSIGN_RE = re.compile(
    r"(?:^|(?<=[\s;,{(]))((?:export\s+|declare\s+-x\s+|set\s+)?([A-Za-z_][A-Za-z0-9_.\-]*)"
    r"[\"']?\s*[:=]\s*)([\"'])")
_SECRET_NAME_RE = re.compile(r"(?i)" + _SECRET_NAME)
#: How many rows an unclosed quoted value is followed at most (a quote that never closes ends here).
_OPEN_QUOTE_ROWS = 24


def _close_at(s: str, q: str) -> int:
    """Where ``s`` has its first unescaped ``q`` (``-1``: none)."""
    k, esc = 0, False
    for k, ch in enumerate(s):
        if esc:
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == q:
            return k
    return -1


def _opens_quote(inner: str) -> str:
    """The quote of a QUOTED value that OPENS on this row and does not close on it — of an
    environment line (the row's own assignment) or a secret-named one anywhere on it; ``""`` if
    none. Its next rows are the rest of the value (audit rework #10)."""
    for m in _QUOTED_ASSIGN_RE.finditer(inner):
        if not (m.start() == 0 or _SECRET_NAME_RE.fullmatch(m.group(2))):
            continue
        if _close_at(inner[m.end():], m.group(3)) < 0:
            return m.group(3)
    return ""
#: A terminal row's FRAME (audit rework #9): a box's side rule, a table's pipe, a CLI's gutter
#: (``⎿``, the prompt ``>`` / ``❯`` / ``›``, a bullet) on the left, a side rule on the right. The
#: rules for a whole row — an environment line, a wrapped value's continuation — read what is
#: INSIDE it; the frame is kept as it is.
_FRAME_L_RE = re.compile(r"^(\s*(?:[│┃║╎╏┆┇┊┋|⎿>❯›●⏺•▌]\s*)*)")
_FRAME_R_RE = re.compile(r"(\s*[│┃║╎╏┆┇┊┋|▐]\s*)$")
#: An environment assignment as a row's whole content (inside its frame).
_ENV_INNER_RE = re.compile(
    r"^((?:export\s+|declare\s+-x\s+|set\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*)(\S.*)$")
_SETENV_INNER_RE = re.compile(r"^(setenv\s+[A-Za-z_][A-Za-z0-9_]*\s+)(\S.*)$")


def _frame(line: str) -> tuple:
    """``(left, inner, right)`` of a terminal row — its frame and what is inside it."""
    left = _FRAME_L_RE.match(line).group(1)
    rest = line[len(left):]
    m = _FRAME_R_RE.search(rest)
    right = m.group(1) if m and m.start() > 0 else ""
    return left, rest[:len(rest) - len(right)] if right else rest, right


def _value(m: re.Match) -> str:
    v = m.group(2)
    if v.startswith(('"', "'")):
        q = v[0]
        return m.group(1) + q + REDACTED + (q if len(v) > 1 and v.endswith(q) else "")
    return m.group(1) + (v if v == REDACTED else REDACTED)


def redact(text) -> str:
    """``text`` with every credential-shaped value replaced by ``[redacted]`` (see the module)."""
    t = str(text or "")
    if not t:
        return t
    # a key block keeps its ROWS (every row of it redacted): a redacted screen lines up with the
    # raw one row for row, so evidence can be cut from it at the same positions (rework #6)
    t = _PEM_RE.sub(lambda m: m.group(1) + re.sub(r"[^\n]+", REDACTED, m.group(2)) + m.group(3), t)
    t = _ENV_LINE_RE.sub(lambda m: m.group(1) + REDACTED, t)
    t = _SETENV_RE.sub(lambda m: m.group(1) + REDACTED, t)
    t = _URL_CRED_RE.sub(lambda m: m.group(1) + REDACTED + m.group(3), t)
    t = _QUERY_RE.sub(lambda m: m.group(1) + REDACTED, t)
    t = _BEARER_RE.sub(lambda m: m.group(1) + REDACTED, t)
    t = _TOKEN_WORD_RE.sub(lambda m: m.group(1) + REDACTED, t)
    for rx in _TOKEN_RES:
        t = rx.sub(REDACTED, t)
    t = _ASSIGN_RE.sub(_value, t)
    lines = t.split("\n")
    rows = [_frame(ln) for ln in lines]
    # the RAW rows, line for line (every rule above keeps the row count): where a quoted value
    # OPENED is read there — its row's rule already replaced the opening quote
    raw = [_frame(ln)[1] for ln in str(text).split("\n")]
    if len(raw) != len(lines):
        raw = [inner for _l, inner, _r in rows]
    for k, (left, inner, right) in enumerate(rows):
        # an environment line INSIDE a frame (a box, a table, a gutter): the whole value
        for rx in (_ENV_INNER_RE, _SETENV_INNER_RE):
            m = rx.match(inner)
            if m and m.group(2) != REDACTED:
                inner = m.group(1) + REDACTED
                lines[k], rows[k] = left + inner + right, (left, inner, right)
                break
    # A QUOTED value the terminal wrapped (audit rework #10): from the row it opened on, every
    # following row is the value — spaces and all — up to its closing quote (kept, with what
    # follows it), inside each row's frame
    quote, since = "", 0
    for k in range(len(lines)):
        left, inner, right = rows[k]
        if quote:
            since += 1
            at = _close_at(inner, quote)
            if at < 0:
                if inner.strip():
                    inner = REDACTED
                if since >= _OPEN_QUOTE_ROWS:
                    quote = ""
            else:
                inner = (REDACTED if inner[:at].strip() else inner[:at]) + inner[at:]
                quote = ""
            lines[k], rows[k] = left + inner + right, (left, inner, right)
            continue
        quote, since = _opens_quote(raw[k]), 0
    # a value cut by the terminal's wrap: the next row (inside its frame) only continues it
    for k in range(1, len(lines)):
        left, inner, right = rows[k]
        above = rows[k - 1][1].rstrip().rstrip("\"'`")
        m = _CONTINUATION_RE.match(inner)
        if above.endswith(REDACTED) and m and REDACTED not in inner:
            inner = m.group(1) + REDACTED + m.group(3)
            lines[k], rows[k] = left + inner + right, (left, inner, right)
    return "\n".join(lines)

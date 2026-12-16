"""input_ledger.py — every human message that enters a pane, recorded where it is still exact.

WHY THIS EXISTS. Chat history has been reconstructing "what the operator said" by PARSING THE
SCREEN, and a screen is the wrong place to look for it. A live corpus of all eight agent CLIs
(``agent_observatory/tests/fixtures/cli_corpus/``) says so plainly:

  * codex never paints the submitted prompt at all — 65 captures, ZERO user blocks — so no parser
    can recover a turn that was really sent;
  * claude paints it and then TEARS it, so a mid-repaint capture yields `❯ user` blocks that are
    the model's own prose, and the archive stored those as things the operator typed;
  * grok shows one turn at a time and antigravity merges identical prompts by text, so neither can
    express the same message sent twice.

None of that is fixable downstream: the information is destroyed before the store sees it. But it
is never destroyed HERE. Both routes into a pane — the Live Session composer over
``POST /sessions/{sid}/input`` and the Terminal page over the ``/attach/{sid}`` WebSocket —
converge on ``PtySession.write_async``, where the bytes a person sent are still exactly the bytes
a person sent.

THE THREE RULES THIS MODULE EXISTS TO GET RIGHT (each one a defect the reviewer caught in the
first cut, and each one a card requirement):

1. NOTHING UNDELIVERED IS EVER RECORDED. Assembly and recording are separate steps: ``assemble``
   produces CANDIDATES and mutates nothing durable, ``commit`` assigns the sequence numbers.
   ``PtySession.deliver_input`` writes FIRST and assembles only ``data[:written]``, so the ledger
   never sees a byte the kernel refused — a partial write records the prefix that landed (those
   characters really are in the child's line editor) and a refused write records nothing at all.
   A message the PTY refused was never said to anybody, and the transcript must not claim it was.

2. THE SOURCE IS DECLARED, NEVER INFERRED FROM THE ROUTE. ``POST /input`` is not "the composer" —
   it is also crew briefings, conveyor setup, ``/model``, loop-engine commands and control keys,
   all of which go through one funnel in ``observatory.actions``. Labelling those
   ``observatory_sendbox`` would file machine traffic as things a person typed. A caller that does
   not name a HUMAN source produces NO ledger event at all; only the Live Sessions composer and
   the interactive terminal name one.

3. ONE SUBMISSION IS ONE TURN. A multiline message — typed with a newline, or pasted — is one
   thing a person sent, and the card requires it stored as one turn. ``atomic=True`` (a whole
   composer message) keeps embedded newlines as TEXT and ends the turn at the trailing submit;
   keystroke input ends a turn at each Enter, except inside a bracketed paste, where newlines are
   the paste's own.

THE LOAD-BEARING FIELD IS ``seq``. Turn identity has been the whole problem in this area: an old
echo re-rendering on screen and the same sentence genuinely sent twice look identical to any text
comparison. A monotonic per-session counter tells them apart without comparing text at all.

The ledger holds ONLY human input. Assistant prose, tool calls and code changes keep coming from
the screen parsers, which is what they are good at. Pure stdlib, no I/O — ptyd stays a dumb, fast
PTY multiplexer and the observatory reads this over HTTP like it reads the output ring.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
import time

#: The two human doors, spelled the same as ``chat_history.ingress`` spells them. Plain strings
#: because ptyd may not import the observatory — this is the wire contract between them.
SENDBOX = "observatory_sendbox"
DIRECT = "direct_terminal"
#: The only sources that may produce a ledger event. Anything else — a crew briefing, a conveyor
#: command, a ``/model`` switch, a control key — is machine traffic and is recorded nowhere.
HUMAN_SOURCES = (SENDBOX, DIRECT)

#: How many submitted messages a session remembers. The observatory reads forward from the last
#: seq it consumed, so this only has to cover a poll gap.
DEFAULT_LEDGER_CAP = 512

#: Hard ceiling on ONE unsubmitted line, in characters. The pending line had no bound at all: a
#: pane accumulating a large paste held it in ptyd's memory indefinitely, and nothing ever said so.
#:
#: WHAT HAPPENS AT THE CEILING IS THE DECISION. The line is NOT truncated — the child still holds
#: every byte, and a ledger that quietly recorded a prefix would quote a partial turn as a whole
#: one, which is the failure this whole module exists to prevent. Instead the overflow is recorded:
#: the committed event carries ``over_cap``, exactly as ``gap`` reports discarded events rather
#: than hiding them. A consumer can then refuse to quote it instead of quoting it wrongly.
#:
#: 4 MiB is far above any real prompt (this run's longest operator briefing is ~12 KB) and far
#: below the multi-hundred-MB a wedged paste loop could reach.
MAX_PENDING_CHARS = 4 * 1024 * 1024

#: What a submit strips off the ends. Deliberately NOT ``str.strip()``'s Unicode whitespace class:
#: an NBSP or an ASCII separator is content the child receives, not padding.
_BLANKS = " \t\r\n"
_SUBMIT = ("\r", "\n")
_BACKSPACE = ("\x7f", "\b")
_KILL_LINE = "\x15"        # Ctrl-U
_KILL_WORD = "\x17"        # Ctrl-W
_ABORT = "\x03"            # Ctrl-C — abandons the line; nothing was submitted

#: Control bytes the line editor EATS: they never become characters in the line, and treating them
#: as literal data is not a harmless over-approximation — it is a lost human turn.
#:
#: Measured through a real pty (``machine<byte>draft`` + Enter, what the child actually received;
#: the matrix is re-derived by ``tests/test_input_ledger_matches_a_real_pty.py``). Admitting every
#: unhandled C0 byte as literal — the previous rule — meant a machine leaving ``\x12`` behind put a
#: separator in the ledger's line that the child never had, so Ctrl-W stopped early, the operator's
#: own sentence came out ``machine\x12hello`` and their genuine turn was quarantined as ``mixed``
#: and dropped. Over-quarantining is not the safe side here; it loses exactly what this file exists
#: to keep.
#:
#: 0x12 REPRINT and 0x16 LNEXT are consumed by readline in RAW mode too (reverse-search and
#: quoted-insert), so the two models agree and this is not a canonical-only artefact. Dropping
#: LNEXT and keeping the byte after it is also what quoted-insert does.
#: 0x11/0x13 are flow control, 0x1a/0x1c are signals, 0x04 is EOF (see the known divergence below).
_DISCARDED_CONTROLS = "\x04\x11\x12\x13\x16\x1a\x1c"

#: ANSI/CSI escapes (arrows, home/end, history recall). Dropped rather than modelled: pretending
#: to be a readline would claim a precision this does not have, and the failure mode of dropping
#: them is a slightly wrong line, never an invented one.
#:
#: SS2/SS3 (``ESC N x`` / ``ESC O x``) carry their final byte, and must be matched before the
#: two-byte Fe form: with the application cursor-key mode a TUI sets (DECCKM), the terminal sends
#: arrows as ``ESC O A``..``ESC O D`` (and F1-F4 as ``ESC O P``..``S``), and matching only the
#: ``ESC O`` left the ``A`` behind as a typed letter in the operator's line.
_ESC_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[NO][@-~]|[@-Z\\-_])")
_PASTE_START, _PASTE_END = "\x1b[200~", "\x1b[201~"

#: An escape sequence CUT BY THE WRITE BOUNDARY — anchored to the end of the chunk, no final byte
#: yet. A PTY write is not framed, so any sequence can be split across two writes, and the one that
#: matters is ``\x1b[201~``: the child's parser holds the fragment and closes the paste when the
#: rest arrives, so a ledger that dropped it would sit in paste mode while the child had left it.
#: Carried to the next ``assemble`` instead, which is what the child does with the same bytes.
_ESC_PARTIAL_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*)?\Z")
#: Bound on that carry. The longest thing worth waiting for is a paste marker (6); past this a
#: lone ESC is a keypress, not a truncated sequence, and holding it would corrupt the next write.
_ESC_CARRY_MAX = 16

#: A MODIFIED Enter — Alt/Meta (``ESC \r``), CSI-u (``ESC [13;<mods>u``, kitty/foot/wezterm) and
#: xterm's modifyOtherKeys (``ESC [27;<mods>;13~``). Near-universally these mean "newline inside
#: the message", not "submit"; plain Enter submits.
#:
#: Treating them as a plain submit split ONE message into TWO durable turns — an invented turn,
#: through the very door this ledger exists to make honest. Letting the CSI form fall to _ESC_RE
#: was the mirror failure: the sequence vanished and the two lines fused with no newline between
#: them. A held message is completed by the next real Enter; a split one cannot be rejoined, so
#: this is the safe direction. A CLI that genuinely submits on a modified Enter is a declared
#: per-CLI exception for the consumer, evidenced by capture — never assumed here.
#: The mods group is optional for CSI-u: kitty sends a bare ``ESC [13u`` when no modifier is held.
#: Neither door emits that today (both are xterm.js, which never negotiates the protocol), but a
#: front-end swap must not silently turn a newline back into a submit.
_META_SUBMIT_RE = re.compile(r"\x1b(?:[\r\n]|\[13(?:;\d+)?u|\[27;\d+;13~)")


def _fold_escapes(text: str) -> "tuple[str, list[int]]":
    """Drop escape sequences, turning modified Enters into newlines and saying WHERE.

    Used by the atomic path, which cannot walk character by character. The offsets are into the
    returned string, so the caller can shift them onto the pending line.
    """
    out: list[str] = []
    metas: list[int] = []
    pos = 0
    while pos < len(text):
        m = _META_SUBMIT_RE.match(text, pos)
        if m:
            metas.append(len(out))
            out.append("\n")
            pos = m.end()
            continue
        m = _ESC_RE.match(text, pos)
        if m:
            pos = m.end()
            continue
        out.append(text[pos])
        pos += 1
    return "".join(out), metas


def _is_word_char(ch: str) -> bool:
    """A WERASE word character, as the kernel's line discipline counts them.

    ASCII alphanumerics and ``_``. Everything else ends a word — including every non-ASCII
    character, because ``n_tty`` classifies BYTES with a C-locale ``isalnum``, so each byte of a
    UTF-8 sequence is a boundary. That is not a guess: it is what a real pty was measured doing
    (``tests/test_input_ledger_matches_a_real_pty.py`` re-derives it on every run).
    """
    return ch == "_" or (ch.isascii() and ch.isalnum())


def _werase_keep(pending: str) -> int:
    """How much of ``pending`` survives one Ctrl-W, matching the kernel byte for byte.

    Linux ``n_tty`` skips any trailing NON-word characters, then erases the run of word
    characters behind them, and stops at the first word boundary it meets after that.

    Two earlier cuts of this got it wrong in the direction that matters. Matching only ``" "``
    erased a machine's tab-terminated word along with its authorship, so the operator's next word
    committed as a CLEAN turn while the child still held ``machine\\thello``. Widening to a
    whitespace set fixed the tab and left the same hole open for ``machine\\xa0hello``,
    ``machine-hello`` and ``machine\\x1fhello`` — every separator that is not whitespace. The rule
    was never about whitespace at all.

    Erasing LESS than the child is still the safe rounding direction — a foreign run we keep is
    quarantined as ``mixed``, a foreign run we erase is put in the operator's mouth — but the
    right answer is to erase exactly what the child erases, which is what this does.
    """
    i, seen_word = len(pending), False
    while i > 0:
        if _is_word_char(pending[i - 1]):
            seen_word = True
        elif seen_word:
            break
        i -= 1
    return i


def line_digest(text) -> str:
    """The fingerprint of a submitted line: sha1 of its whitespace-collapsed text, 16 hex chars.
    A wire contract — a reader computes the same from the text it holds."""
    flat = " ".join(str(text or "").split())
    return hashlib.sha1(flat.encode("utf-8", "surrogatepass")).hexdigest()[:16]


_PHYSICAL_SPLIT_RE = re.compile(r"\r\n|\r|\n")


def physical_parts(text) -> list:
    """One fingerprint per non-blank physical line of ``text``, in order: ``{digest, chars,
    command}`` — what a reader needs to pair a multi-line machine line with the goals a CLI made
    of it, line by line, without its words ever being recorded."""
    return [{"digest": line_digest(part), "chars": len(part),
             "command": part.lstrip().startswith("/")}
            for part in _PHYSICAL_SPLIT_RE.split(str(text or "")) if part.strip()]


def is_human(source) -> bool:
    """True only for a declared HUMAN source (see rule 2 above)."""
    return str(source or "") in HUMAN_SOURCES


@dataclass(frozen=True)
class _Pending:
    """A pending line captured WITHOUT joining or copying it — see ``assemble``'s snapshot.

    Holds the live parts list BY REFERENCE plus the count that was current when it was taken.
    Later appends mutate that list, and reading only ``parts[:count]`` ignores them; ``_erase``
    and the setter build a NEW list, so this one keeps the state it captured either way. O(1) to
    take, and the copy happens only if a rollback actually occurs — which
    ``PtySession.deliver_input`` never does.

    ``str(...)`` and ``len(...)`` still answer, so a caller holding the old string contract works.
    """
    parts: list
    count: int = 0
    length: int = 0

    def __str__(self) -> str:
        return "".join(self.parts[:self.count])

    def __len__(self) -> int:
        return self.length


class InputLedger:
    """Per-session assembly of raw PTY input into submitted-message events.

    ONE LINE EDITOR, MANY WRITERS. A PTY has a single input line, and everything that writes to
    this session shares it: the composer, the terminal keyboard, crew briefings, ``/model``,
    control keys. So the pending line is not "the human's line" — it is whatever the child's line
    editor currently holds, and its characters may have come from different writers. The ledger
    therefore records WHO CONTRIBUTED each character, and a submission is a clean human turn only
    when every character in it came from one human door. A line a machine helped compose is still
    committed (it really was submitted) but is marked ``mixed`` so no durable writer can quote it
    as something a person said.
    """

    __slots__ = ("_parts", "_parts_len", "_joined", "_events", "_seq", "_cap", "_in_paste",
                 "_runs", "_evicted_upto", "_pending_esc", "_meta_enters", "_over_cap",
                 "_line", "_machine")

    def __init__(self, cap: int = DEFAULT_LEDGER_CAP) -> None:
        self._parts, self._parts_len, self._joined = [], 0, ""
        self._over_cap = False
        self._in_paste = False
        # WHICH newlines in the pending line came from a MODIFIED Enter, as offsets — the same
        # offset idiom as ``_runs``, and shrunk by the same rules.
        #
        # Recording the encoding is the contract, and interpreting it away was a defect. Folding a
        # modified Enter into a bare "\n" makes it indistinguishable from a newline the operator
        # pasted or typed, so the per-CLI exception the design promises the consumer — "this CLI
        # SUBMITS on Alt-Enter" — becomes unimplementable: the consumer cannot tell which "\n" to
        # split on. Worse, it is retroactive. Every event written before the field existed loses
        # the distinction for good, so the exception could never be applied to old turns even after
        # the capture runs. This stays CLI-agnostic: it says what the terminal encoded, never which
        # CLI is reading.
        self._meta_enters: list[int] = []
        # A trailing escape sequence the last write cut in half (see _ESC_PARTIAL_RE). Prepended
        # to the next write so the ledger sees the same stream the child's parser does.
        self._pending_esc = ""
        # WHO WROTE WHICH CHARACTERS, as ``(offset into _pending, source)`` boundaries: a run
        # extends to the next boundary, or to the end of the line. A per-character list says the
        # same thing and is simpler to read, but it costs a reference per character — ~9 bytes each
        # against the line's 1 — and ``assemble`` snapshots it on every write, which turns a long
        # pending line into quadratic work. Writers change a handful of times per line, so this is
        # the same information in a handful of tuples.
        self._runs: list[tuple[int, str]] = []
        self._events: list[dict] = []
        self._seq = 0
        self._cap = max(1, int(cap))
        self._evicted_upto = 0         # highest seq the cap has thrown away (gap detection)
        # EVERY submitted line, whoever wrote it, numbered in the order the child received it
        # (``line``), and the machine-only ones as a fingerprint (``machine_since``). The ledger
        # still records no machine TEXT and spends no ``seq`` on one; this is the order a reader
        # needs to tell a person's line from a machine's identical one queued in the same tty
        # (a wavefront goal: agent_observatory/observatory/wavefront_session.py).
        self._line = 0
        self._machine: list[dict] = []

    @property
    def _pending(self) -> str:
        """The pending line, materialised from its parts on demand.

        WHY A BUFFER AND NOT A STRING. ``_add`` is called ONCE PER CHARACTER — 819,200 times for
        800 KiB — and ``self._pending += ch`` copies the whole line each time, because CPython's
        in-place concat optimisation applies to local names with one reference and not to an
        instance attribute. That is O(n^2): measured 0.21s at 100 KiB, 2.94s at 400, 11.36s at
        800, 45.58s at 1600 — a pane with a large unsubmitted paste could hold ptyd's write path
        for the better part of a minute.

        Reads join and cache; the cache is dropped on the next append. Every existing reader —
        ``len()``, slicing, ``rollback``, ``commit`` — keeps working against a plain ``str``.
        """
        if self._joined is None:
            self._joined = "".join(self._parts)
        return self._joined

    @_pending.setter
    def _pending(self, value: str) -> None:
        self._parts = [value] if value else []
        self._parts_len = len(value)
        self._joined = value

    def _add(self, text: str, source) -> None:
        """Append `text` to the pending line, remembering who wrote it.

        Per character, and the distinction is the whole point. A flat "everyone who ever touched
        this line" set makes an ERASED writer permanent: a machine leaves a half-typed ``/model``
        on the shared line, the operator backspaces it away and types their own sentence, and the
        submitted text is theirs alone — but the line still remembers the machine and the turn is
        quarantined as ``mixed``. Authorship has to shrink with the text it describes.
        """
        if not text:
            return
        src = str(source or "")
        if not self._runs or self._runs[-1][1] != src:
            self._runs.append((self._parts_len, src))
        # APPEND, NEVER CONCATENATE. Coalescing into `self._parts[-1] += text` looks tidier and is
        # the same O(n^2) moved one level down — measured 44.5s at 1600 KiB against 3.4s here.
        self._parts.append(text)
        self._parts_len += len(text)
        self._joined = None
        if self._parts_len > MAX_PENDING_CHARS:
            self._over_cap = True

    def _erase(self, keep: int) -> None:
        """Shrink the pending line to `keep` characters, dropping their authorship with them."""
        keep = max(0, keep)
        self._pending = self._pending[:keep]
        while self._runs and self._runs[-1][0] >= keep:
            self._runs.pop()
        while self._meta_enters and self._meta_enters[-1] >= keep:
            self._meta_enters.pop()

    def _take(self) -> dict:
        """Close the pending line into a candidate message and reset it.

        The contributors are the writers of the characters that SURVIVE into the recorded text —
        blank padding the submit strips off is not part of what anyone will quote, so a machine
        that left only spaces behind did not help write the operator's words.

        "Blank" means ASCII space, tab and newline, and nothing else. ``str.strip`` also removes
        NBSP, EM SPACE, NEL and the ASCII separators, and those are real content to the child: a
        machine that leaves them in the line changed what the CLI receives, so it stays a
        contributor even though the recorded text does not show its characters.
        """
        raw, runs, metas = self._pending, self._runs, self._meta_enters
        self._pending, self._runs, self._meta_enters = "", [], []
        over_cap, self._over_cap = self._over_cap, False
        start, end = len(raw) - len(raw.lstrip()), len(raw.rstrip())
        sources: tuple = ()
        for i, (at, src) in enumerate(runs):
            if src in sources:
                continue
            stop = runs[i + 1][0] if i + 1 < len(runs) else len(raw)
            if (at < end and stop > start) or any(ch not in _BLANKS for ch in raw[at:stop]):
                sources = sources + (src,)
        # Rebased onto the recorded text, and only the ones inside it: a modified Enter in the
        # padding the submit strips off is not in what anyone will quote, so it is not reported.
        return {"text": raw[start:end], "sources": sources, "over_cap": over_cap,
                "meta_enters": tuple(p - start for p in metas if start <= p < end)}

    # -- assemble (no durable effect) -------------------------------------
    def assemble(self, data: bytes, source=None, *,
                 atomic: bool = False,
                 truncated: bool = False) -> "tuple[list[dict], str, bool, tuple, str, tuple]":
        """Turn one write's bytes into candidate messages.

        ``source`` is the writer of THESE bytes; it is attributed to the characters they add, and
        NOT to a line they merely submit. That asymmetry is the point: a person pressing Enter on
        a line a machine typed did not write that line, and a machine's Enter on a line a person
        typed does not take the person's words away.

        ``truncated`` says the PTY refused part of this write. It is accepted for the caller's
        benefit and **changes nothing here**, which is the whole lesson of this method's history.

        The ledger assembles ``data[:written]`` — precisely the bytes the child received — so the
        only correct model of the child is the one that ignores what was *intended*. Two separate
        cuts forgot that and both diverged. The first left bracketed-paste mode on truncation, so
        the next Enter committed an event for a message the child had not submitted: the ledger
        inventing a human turn. The second discarded a half-written escape on truncation, on the
        theory that its continuation was refused and never coming — but the child holds that same
        fragment, and when the rest arrives (a retry, the operator finishing the paste) the child
        completes the marker and submits while the ledger, having thrown its half away, records
        nothing and keeps ``pasted body1~`` in the line forever.

        So: a partial write is just a shorter write. The paste state and the escape carry both
        follow the bytes that landed, exactly as the child's parser does. When a terminator is
        genuinely lost the child is stuck too, and the operator's Ctrl-C — which abandons the line
        in both — is what ends it. Nothing is invented and nothing is dropped on either path.

        Returns ``(messages, prior_pending, prior_paste, prior_runs, prior_esc, prior_metas)``
        — the caller passes the last five back to ``rollback`` if the write does not land. Nothing
        here is recorded: no sequence number is spent and no event exists until ``commit``.
        """
        # LAZY SNAPSHOT. This is the rollback state, and `rollback`'s own docstring says
        # `PtySession.deliver_input` never uses it — it writes first and assembles only the prefix
        # that landed. Materialising `self._pending` here joined the WHOLE line on every call, for
        # an undo production never performs: 2.54s of `str.join` in an 800 KiB run, and the second
        # half of the O(n^2). The parts tuple restores the same line and costs nothing.
        prior, prior_paste = _Pending(self._parts, len(self._parts), self._parts_len), self._in_paste
        prior_runs = tuple(self._runs)          # a copy: the list below mutates in place
        prior_esc = self._pending_esc
        prior_metas = tuple(self._meta_enters)
        try:
            text = data.decode("utf-8", "replace")
        except Exception:                                            # noqa: BLE001
            return [], prior, prior_paste, prior_runs, prior_esc, prior_metas
        # The fragment the previous write was cut off mid-sequence, put back in front of the bytes
        # that continue it. Cleared first: every path below either consumes it or re-stashes it.
        carried = self._pending_esc
        if carried == "\x1b" and text and text[0] not in "[]":
            # A BARE ESC rejoins the next write only as a CSI/OSC introducer: those are the
            # multi-byte sequences whose tail would otherwise fall through as typed text (the
            # paste terminator case above). Anything else means the write that ended in ESC was
            # the Escape KEY, and the child, which got it in a separate read, saw it that way.
            # Rejoining it anyway made ``ESC`` + ``We are…`` an ``ESC W`` (Fe) sequence for
            # _ESC_RE, and the first letter of the next message vanished from the ledger while
            # the child received it intact. A truncated Alt-key or Alt-Enter cut exactly after
            # its ESC now reads as Esc + key, which is what a child reading it apart sees too.
            carried = ""
        text, self._pending_esc = carried + text, ""
        if atomic:
            # A whole composer message: embedded newlines are TEXT, and only a trailing submit
            # ends it. Splitting on them is what turned one multiline message into several turns.
            #
            # The composer also sends the text and its Enter as TWO writes 0.15 s apart (see
            # observatory.actions.send_to_pane_by_id — it splits them deliberately, to beat a
            # TUI redraw race). So a payload with no trailing submit accumulates, and the write
            # that carries the submit closes whatever accumulated. Treating each write as its own
            # message would lose every composer turn on the real path.
            body = _ESC_RE.sub("", text.replace(_PASTE_START, "").replace(_PASTE_END, ""))
            submitted = body.endswith(_SUBMIT)
            self._add(body.rstrip("\r\n"), source)
            if not submitted:
                return [], prior, prior_paste, prior_runs, prior_esc, prior_metas
            taken = self._take()
            return ([taken] if taken["text"] else []), prior, prior_paste, prior_runs, prior_esc

        out: list[dict] = []
        i = 0
        while i < len(text):
            if text.startswith(_PASTE_START, i):
                self._in_paste, i = True, i + len(_PASTE_START)
                continue
            if text.startswith(_PASTE_END, i):
                self._in_paste, i = False, i + len(_PASTE_END)
                continue
            m = _META_SUBMIT_RE.match(text, i)
            if m:
                # A modified Enter: a newline WITHIN the message, not the end of it. Checked before
                # _ESC_RE, which would otherwise swallow the CSI forms whole and fuse the lines.
                # The offset is recorded so the consumer can apply a per-CLI "this one SUBMITS"
                # exception — but NOT inside a bracketed paste, where these bytes are pasted
                # content and never a submit encoding at all.
                if not self._in_paste:
                    self._meta_enters.append(len(self._pending))
                self._add("\n", source)
                i = m.end()
                continue
            m = _ESC_RE.match(text, i)
            if m:
                i = m.end()
                continue
            if text[i] == "\x1b":
                # An ESC that is not a COMPLETE sequence. If the rest of the chunk is a valid
                # prefix of one, this write simply ended in the middle of it — hold it for the
                # next write rather than dropping the ESC and letting its tail ("[201~") fall
                # through as literal typed text, which is how a paste terminator went missing
                # and stranded the ledger in paste mode.
                rest = text[i:]
                if len(rest) <= _ESC_CARRY_MAX and _ESC_PARTIAL_RE.match(rest):
                    self._pending_esc = rest
                    break
            ch = text[i]
            i += 1
            if ch in _SUBMIT:
                if self._in_paste:
                    self._add("\n", source)   # a newline INSIDE a paste is the paste's own text
                    continue
                taken = self._take()          # closes the line and its authorship either way
                if taken["text"]:
                    out.append(taken)
                continue
            if ch == _ABORT:
                self._erase(0)                # the line was abandoned, and so is its authorship
                # ...and so is any paste it was in the middle of. This is the ONLY way out of a
                # paste whose terminator was genuinely lost rather than merely split, and it is
                # the operator's own keystroke rather than a guess of ours: Ctrl-C abandons the
                # line in the child too, so following it invents nothing. Without this the
                # ledger would mirror a stuck child forever with no way back.
                self._in_paste = False
            elif ch in _BACKSPACE:
                self._erase(len(self._pending) - 1)
            elif ch == _KILL_LINE:
                self._erase(0)
            elif ch == _KILL_WORD:
                self._erase(_werase_keep(self._pending))
            elif ch in _DISCARDED_CONTROLS or ch == "\x1b":
                # Eaten by the line editor, so it never becomes a character in the line. See
                # _DISCARDED_CONTROLS — this list is measured, and both directions cost a turn:
                # keeping one the child ate quarantines a genuine human sentence, dropping one the
                # child kept launders a machine's.
                #
                # ESC rides along here for a different reason: escape sequences are modelled above
                # (matched, carried across a write boundary, or discarded), and admitting a bare
                # ESC as text would put terminal chatter into the operator's sentence.
                #
                # KNOWN DIVERGENCE: ^D is EOF and the kernel SUBMITS the line on it; this drops it
                # instead, so a ^D-terminated line is held until the next real Enter — a missing
                # turn, never an invented one.
                pass
            else:
                # Everything else is LITERAL DATA, control byte or not. ``ch >= " " or ch == "\t"``
                # was the older rule and it silently dropped every C0 byte, so a machine writing
                # ``machine\x1f`` left a separator the child accepted and stopped Ctrl-W at, while
                # the ledger never saw it, erased the whole line, and recorded the operator's next
                # word as a CLEAN turn. Same laundering as the tab, one layer earlier.
                self._add(ch, source)
        return out, prior, prior_paste, prior_runs, prior_esc, prior_metas

    def rollback(self, prior_pending: str, prior_paste: bool, prior_runs: tuple,
                 prior_esc: str = "", prior_metas: tuple = ()) -> None:
        """Undo an ``assemble`` whose write never landed — the half-typed line is unchanged on
        screen, so it must be unchanged here.

        ``PtySession.deliver_input`` does not use this: it writes first and assembles only
        ``data[:written]``, so it never has an unlanded write to undo. This is for a caller that
        assembles BEFORE writing, and it takes all four parts together on purpose — restoring the
        text without its authorship leaves characters nobody wrote, and a line with no human
        contributor is recorded as nothing at all, so the half-typed sentence would vanish at the
        next Enter. ``prior_esc`` defaults to empty only so an older 3-argument caller still
        compiles; a caller that carries escape state must pass all four, or a fragment from the
        undone write survives into the next one.
        """
        if isinstance(prior_pending, _Pending):
            self._parts = list(prior_pending.parts[:prior_pending.count])
            self._parts_len, self._joined = prior_pending.length, None
        else:
            self._pending = prior_pending          # a caller holding the old str contract
        self._in_paste = prior_paste
        self._runs = list(prior_runs)
        self._pending_esc = prior_esc
        self._meta_enters = list(prior_metas)

    # -- commit (the only thing that records) -----------------------------
    def commit(self, messages, source: str = "") -> list[dict]:
        """Record delivered messages.

        Each message carries the sources that CONTRIBUTED ITS CHARACTERS (``assemble`` collected
        them); ``source`` is only a fallback for a caller that hands over bare strings. Three
        outcomes, and the middle one is the one that matters:

          * no human contributor            -> nothing recorded, no sequence number spent (rule 2)
          * human and machine contributors  -> recorded, and marked ``mixed``: the line really was
            submitted, but part of it was not written by a person, so no durable writer may quote
            it as something the operator said. Left for the classification layer to quarantine.
          * one human door only             -> a clean turn.
        """
        if not messages:
            return []
        now = time.time()
        out = []
        for msg in messages:
            if isinstance(msg, dict):
                text, sources = msg.get("text", ""), tuple(msg.get("sources") or ())
                metas = tuple(msg.get("meta_enters") or ())
            else:
                metas = ()
                text, sources = msg, (source,)
            if not sources:
                sources = (source,)
            humans = [s for s in sources if is_human(s)]
            self._line += 1
            if not humans:
                # `command`: a `/` line — most CLIs take it as a command, not a turn. Says that
                # much about the text and no more. `parts`: the same per PHYSICAL line (an atomic
                # write keeps its newlines in one line here, but the child's tty hands them over
                # one by one, and a CLI may take the first as a command and the next as a turn).
                self._machine.append({"line": self._line, "at": now,
                                      "digest": line_digest(text), "chars": len(text),
                                      "command": text.lstrip().startswith("/"),
                                      "parts": physical_parts(text)})
                continue
            self._seq += 1
            event = {"seq": self._seq, "line": self._line, "source": humans[0], "at": now,
                     "text": text}
            if metas:
                # WHERE in `text` a newline came from a modified Enter rather than from typed or
                # pasted content. Present only when there is one, so the common event is unchanged.
                event["modified_enters"] = list(metas)
            if len(set(humans)) > 1 or any(not is_human(s) for s in sources):
                event["mixed"] = True
            event["sources"] = list(sources)
            if msg.get("over_cap"):
                # REPORTED, NOT HIDDEN, exactly as `gap` reports discarded events: this line grew
                # past MAX_PENDING_CHARS while it was being composed. The text is whole — nothing
                # was truncated — but a consumer that cares about memory, or about quoting a very
                # large turn, now knows instead of finding out from a resident-set graph.
                event["over_cap"] = True
            self._events.append(event)
            out.append(event)
        if len(self._events) > self._cap:
            self._evicted_upto = self._events[-self._cap - 1]["seq"]
            del self._events[:-self._cap]
        if len(self._machine) > self._cap:
            del self._machine[:-self._cap]
        return out

    # -- read side --------------------------------------------------------
    def since(self, after_seq: int = 0) -> list[dict]:
        """Events with ``seq`` greater than ``after_seq``, oldest first.

        The reader keeps the last seq it consumed, so a slow poll or a restart re-reads exactly
        what it missed and nothing it already holds — exactly-once with no content comparison.
        """
        return [e for e in self._events if e["seq"] > int(after_seq or 0)]

    def gap_after(self, after_seq: int = 0) -> int:
        """How many submitted messages after ``after_seq`` the cap threw away before they were
        read. 0 = the reader can trust that ``since()`` is everything it missed.

        Without this a slow or restarted reader gets a SHORT answer that looks exactly like a
        complete one — the ledger's whole promise (exactly once, no content comparison) would
        quietly become "exactly once unless you were away too long". A reader that sees a gap can
        say so in the transcript instead of pretending the operator never spoke.
        """
        after = int(after_seq or 0)
        return max(0, self._evicted_upto - after)

    def machine_since(self, after_line: int = 0) -> list[dict]:
        """The machine-only submitted lines after ``after_line``: ``{line, at, digest, chars,
        command, parts}`` (``parts``: the same fingerprint per physical line).

        No text — a machine's words are never quoted from here — only ``line_digest`` of it, so a
        reader holding a line's text can tell whether this is that line."""
        return [dict(m) for m in self._machine if m["line"] > int(after_line or 0)]

    @property
    def line(self) -> int:
        """How many lines have been submitted, by anyone (0 = none)."""
        return self._line

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def first_seq(self) -> int:
        """Oldest seq still retained (0 when the ledger is empty)."""
        return self._events[0]["seq"] if self._events else 0

    @property
    def evicted_upto(self) -> int:
        """Highest seq the cap has discarded (0 = nothing was ever discarded)."""
        return self._evicted_upto

    def pending(self) -> str:
        """The message being typed and NOT yet submitted. Never a turn."""
        return self._pending

    def pending_writers(self) -> tuple:
        """Who wrote ANY character of the pending line, blanks included, in order of first
        appearance — what the ``exact`` line guard needs (a space typed by someone else is a
        change too; :meth:`pending_sources` leaves blank-only runs out on purpose)."""
        raw = self._pending
        runs = self._runs
        out: tuple = ()
        for i, (at, src) in enumerate(runs):
            stop = runs[i + 1][0] if i + 1 < len(runs) else len(raw)
            if src not in out and stop > at:
                out = out + (src,)
        return out

    def pending_sources(self) -> tuple:
        """Who wrote the NON-BLANK characters of the pending line, in order of
        first appearance. Empty when nothing but padding is pending.

        This is what a "send only into a clean line" guard needs: a pending
        draft typed in the terminal, a half-typed machine command, or both."""
        raw = self._pending
        runs = self._runs
        out: tuple = ()
        for i, (at, src) in enumerate(runs):
            stop = runs[i + 1][0] if i + 1 < len(runs) else len(raw)
            if src not in out and any(ch not in _BLANKS for ch in raw[at:stop]):
                out = out + (src,)
        return out

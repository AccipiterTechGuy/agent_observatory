"""Phase 5 item 3's operator half: no send may report success for a turn the transcript refused.

WHY THIS FILE EXISTS. The send route has carried `chat_history_skipped` since item 3 landed, and
`static/app.js` had ZERO readers of it — the API told the truth and the operator was told "sent ✓"
while the turn was missing from their transcript.

WHAT THE LAST PASS ACTUALLY SHIPPED, AND HOW THIS FILE MISSED IT. The fix was written inline into
ONE send caller, and the check here was `"d.chat_history_skipped" in _APP_JS` — a substring against
a 6,000-line file. There are THREE callers of `/api/pane/{addr}/send`, and the one that got the fix
was the Talk page's. The live page's composer — the box the operator actually types into — and
`answerPrompt` both still said "sent ✓" unconditionally, and every assertion in this file passed.
The route's own comment in `api/pane_actions.py` inventoried the readers as "1288 and 5704" and had
undercounted them the same way.

That is the ninth name-bound test on this card and the first that hid a HALF-DONE fix rather than a
absent one, so the structure here changed:

  * the callers are FOUND by scanning app.js for the endpoint, and the scan's result is asserted
    against the list below — a fourth caller fails this file instead of silently escaping it;
  * every caller found is EXECUTED, in node, against real response shapes;
  * the decision itself is one function (`sendNotice`), executed once over the whole matrix.

WHY NODE AND NOT CHROME. The last pass disclosed that `var skipped = (false &&
d.chat_history_skipped) || [];` passes every substring assertion, and concluded only a browser
could cross that. Wrong: node is already a dependency of this suite
(`test_head_voice_assignment.py` drives voice.js through exactly this harness;
`test_train_ui_narrowing.py` supplies the skipif marker), and a `.js` file does not need a DOM to
have its decision executed. Chrome would skip in the auditor's environment; node skips only where
node is absent.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

_STATIC = Path(__file__).resolve().parent.parent / "static"
_APP_JS = (_STATIC / "app.js").read_text(encoding="utf-8")

requires_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

#: Every function that posts to the send endpoint, with the arguments that drive it down its text
#: path and the success wording IT uses. `occurrence` disambiguates same-named functions (there were
#: two `sendToPane` composers until the browser /talk page retired on 2026-10-30). Asserted against a scan of app.js by
#: `test_every_send_caller_in_app_js_is_in_this_list`, so this cannot quietly go stale.
_SITES = [
    ("answerPrompt", 0, "the prompt-box answer path", "1, 0, 3, false", "answered ✓"),
    ("sendToPane", 0, "the LIVE page composer", '{ text: "hi" }', "sent ✓"),
]

#: (name, response body, message SUFFIX the operator must end up with, class)
#: Stated as a suffix because each caller supplies its own success wording; the refusal notice is
#: the shared part and is the whole of what item 3 is about.
_MATRIX = [
    ("a turn the store refused and could NOT queue -> the operator is told it is lost",
     {"ok": True, "sent": True,
      "chat_history_skipped": [{"seq": 5, "reason": "size_cap", "queued": False}]},
     " — NOT saved to the transcript (size_cap)", "bad"),

    ("a refusal the RESCUE queue caught -> deferred, which is not the same event as lost",
     {"ok": True, "sent": True,
      "chat_history_skipped": [{"seq": 5, "reason": "size_cap", "queued": True}]},
     " — transcript deferred (size_cap, queued)", "busy"),

    # ONE lost turn among queued ones is still a loss. A majority verdict here would describe the
    # single turn that actually vanished as merely deferred.
    ("any lost turn makes the whole notice a loss, however many were queued",
     {"ok": True, "chat_history_skipped": [{"reason": "size_cap", "queued": True},
                                           {"reason": "rescue_refused", "queued": False}]},
     " — NOT saved to the transcript (size_cap)", "bad"),

    # Anti-overreach: the common path must not grow a warning, or the warning stops meaning
    # anything. Both the absent field and the empty list are ordinary sends.
    ("an ordinary send still just says sent", {"ok": True, "sent": True}, "", "ok"),
    ("an EMPTY skip list is an ordinary send", {"ok": True, "chat_history_skipped": []}, "", "ok"),
]


def _notice(body: dict, base: str):
    """Replay `sendNotice` in Python, for the no-node path.

    A MODEL, not the authority: `test_sendNotice_itself_executed_over_the_matrix` runs the real
    function over the same matrix, so a divergence fails rather than persisting as a claim."""
    skipped = (body or {}).get("chat_history_skipped") or []
    if not skipped:
        return (base, "ok")
    lost = len([s for s in skipped if not s.get("queued")])
    reason = skipped[0].get("reason")
    if lost:
        return (f"{base} — NOT saved to the transcript ({reason})", "bad")
    return (f"{base} — transcript deferred ({reason}, queued)", "busy")


@pytest.mark.parametrize("name,body,suffix,cls", _MATRIX, ids=[row[0][:48] for row in _MATRIX])
def test_the_decision_the_operator_sees(name, body, suffix, cls):
    assert _notice(body, "sent ✓") == ("sent ✓" + suffix, cls), name


def test_the_status_classes_are_ones_the_stylesheet_actually_HAS():
    """`.composer-status` styles ok / bad / busy and nothing else. The first version of this fix
    used a "warn" class, which would have rendered as unstyled body text — for a message whose
    entire job is to be noticed, the same as not showing it. Checked, not assumed."""
    css = (_STATIC / "app.css").read_text(encoding="utf-8")
    styled = set(re.findall(r"\.composer-status\.(\w+)", css))
    used = {row[3] for row in _MATRIX}
    assert used <= styled, f"status classes with no stylesheet rule: {sorted(used - styled)}"


# ---------------------------------------------------- finding the callers instead of assuming them

#: A `/` here starts a REGEX rather than a division. The conservative half of the standard
#: heuristic — enough for `.replace(/"/g, …)` and `x = /re/`, and it errs toward calling a `/`
#: division, which leaves text alone rather than blanking code.
_REGEX_MAY_FOLLOW = set("(,=:[!&|?{};")


def _code_only(source: str) -> str:
    """`source` with comments and regex-literal bodies blanked to spaces — same length, so offsets
    still line up and the slice can be taken from the original.

    NOT FUSSINESS, AND IT TOOK TWO GOES. The first version of the caller scan matched the endpoint
    named in the COMMENT above `sendNotice` and reported a fourth caller that does not exist — a
    red line for something nobody could go and fix. A comment satisfying a source check is now the
    third time this card has paid for that shape.

    Blanking comments then failed on `esc()`, 4,500 lines above the composers: `.replace(/"/g,
    "&quot;")` is a REGEX, and treating its `"` as opening a string swallowed everything to the
    next quote — so the comment 4,500 lines later was never in comment state to be blanked. The
    lexer has to know regex literals exist, and the scan pointed at a function that has nothing to
    do with sending. Strings are kept intact, which is the whole difficulty: the `//` in
    "http://…" is not a comment, so none of this can be a regex over the text.
    """
    out, i, n, prev = [], 0, len(source), ""
    while i < n:
        c = source[i]
        if c in "\"'`":                                   # a string: opaque, kept as written
            j = i + 1
            while j < n and source[j] != c:
                j += 2 if source[j] == "\\" else 1
            out.append(source[i:min(j + 1, n)])
            i, prev = j + 1, c
        elif source.startswith("//", i):
            j = source.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif source.startswith("/*", i):
            j = source.find("*/", i)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", source[i:j]))
            i = j
        elif c == "/" and (prev == "" or prev in _REGEX_MAY_FOLLOW):
            j, in_class = i + 1, False                    # a regex literal: body blanked
            while j < n and source[j] != "\n":
                ch = source[j]
                if ch == "\\":
                    j += 2
                    continue
                if ch == "[":
                    in_class = True
                elif ch == "]":
                    in_class = False
                elif ch == "/" and not in_class:
                    break
                j += 1
            out.append(" " * (min(j + 1, n) - i))
            i, prev = j + 1, "/"
        else:
            out.append(c)
            if not c.isspace():
                prev = c
            i += 1
    return "".join(out)


#: app.js with its prose removed. Every scan below runs against this and slices the original.
_CODE = _code_only(_APP_JS)


def _enclosing_function(index: int):
    """The `(name, occurrence)` of the function containing `index`, by walking back to the nearest
    declaration. Occurrence counts same-named declarations before it — app.js has two
    `sendToPane`s, which is exactly how the last fix landed in one of them and looked complete."""
    start = _CODE.rfind("function ", 0, index)
    assert start >= 0, f"offset {index} is not inside a function"
    named = re.match(r"function\s+(\w+)", _CODE[start:])
    assert named, f"offset {index} sits in an anonymous function — no caller name to report"
    name = named.group(1)
    occurrence = len(re.findall(rf"(?<![\w.])function {re.escape(name)}\s*\(", _CODE[:start]))
    return name, occurrence


def test_every_send_caller_in_app_js_is_in_this_list():
    """THE GUARD ON THE LIST ITSELF. `_SITES` is what the executed tests below iterate, so a list
    that lags the source would make them prove less while still passing — which is precisely the
    failure this file is being repaired from. The set is derived from app.js each run.

    THE LIMIT, STATED RATHER THAN LEFT TO BE FOUND. This matches the endpoint as a LITERAL, in any
    quoting style app.js uses (`"/send"` today, a template literal tomorrow). A caller that
    assembled the path somewhere else and posted to a variable would not be seen — which is the
    same class of blindness that let the last fix look complete, so it is named here. The endpoint
    is spelled out at all three sites today, and a fourth written the same way is caught."""
    found = {_enclosing_function(m.start()) for m in re.finditer(r"""/send["'`]""", _CODE)}
    listed = {(name, occurrence) for name, occurrence, *_ in _SITES}
    assert found == listed, (
        f"app.js's send callers changed: missing from _SITES {sorted(found - listed)}, "
        f"listed but gone {sorted(listed - found)}")


def _extract_js_function(source: str, name: str, occurrence: int = 0) -> str:
    """The TEXT of the `occurrence`-th `function <name>(…) {…}`, by brace matching.

    ANCHORED ON THE SIGNATURE, NEVER ON THE INTERESTING LINES. The auditor's own instrument
    anchored on the block under test, so deleting the reader broke the EXTRACTOR and reported as a
    traceback instead of a failing assertion — the "a probe that cannot run looks like a probe that
    passed" shape both roles have been caught by. A signature anchor survives every edit inside the
    body, so a gutted reader fails where it should: on behaviour.

    Matching runs on the comment-blanked copy and the slice is taken from the ORIGINAL, so a brace
    in a comment cannot end the block while the extracted text still carries its own explanation.
    Strings are skipped in the match. Template literals are treated as opaque, which would
    mis-handle a `${…}` holding braces — none of these functions has one, and if one appeared the
    extraction would fail loudly at `new Function`, not silently.
    """
    code = _CODE if source is _APP_JS else _code_only(source)
    heads = [m.start() for m in re.finditer(rf"(?:async )?function {re.escape(name)}\s*\(", code)]
    assert len(heads) > occurrence, (
        f"app.js no longer defines occurrence {occurrence} of function {name}() "
        f"— found {len(heads)}; nothing to execute")
    start = heads[occurrence]
    i, depth, opened = code.index("{", start), 0, False
    while i < len(code):
        c = code[i]
        if c in "\"'`":
            i += 1
            while i < len(code) and code[i] != c:
                i += 2 if code[i] == "\\" else 1
        elif c == "{":
            depth, opened = depth + 1, True
        elif c == "}":
            depth -= 1
            if opened and depth == 0:
                return source[start:i + 1]
        i += 1
    raise AssertionError(f"unbalanced braces extracting {name}() from app.js")


# ------------------------------------------------------- the shipped bytes, extracted and executed

#: Builds a function out of app.js's real source over stubbed collaborators, invokes it, and prints
#: what it told the operator. The collaborators are closure variables in app.js, so they arrive as
#: parameters — nothing in any function body is rewritten to make this run. `setStatus` and
#: `setCStatus` record into ONE list because each site calls only its own, and the operator sees
#: whichever spoke last.
_NODE_HARNESS = textwrap.dedent("""
    const [src, call, casesJson] = process.argv.slice(1);
    const cases = JSON.parse(casesJson);
    (async () => {
        const out = [];
        for (const c of cases) {
            const calls = [];
            const rec = (msg, cls) => calls.push([msg, cls]);
            const fetchStub = async () => ({
                ok: c.http_ok !== false,
                json: async () => { if (c.body_throws) throw new Error("not json"); return c.body; },
            });
            // The call is built INSIDE the factory body, because the function under test only
            // exists in that scope — the collaborators it closes over are the parameters.
            const factory = new Function(
                "selPaneId", "fetch", "setStatus", "setCStatus", "markInteract",
                "refreshScreen", "refreshPrompt", "setTimeout",
                src + "\\nreturn function () { return " + call + "; };");
            const invoke = factory("pane-1", fetchStub, rec, rec, () => {},
                                   () => {}, () => {}, () => {});
            const returned = await invoke();
            out.push({ calls: calls, returned: returned === undefined ? null : returned });
        }
        console.log(JSON.stringify(out));
    })().catch((e) => { console.error((e && e.stack) || String(e)); process.exit(1); });
""")


def _run_in_node(name: str, occurrence: int, args: str, cases: list) -> list:
    """Run app.js's real `name` (plus the shared `sendNotice` it consults) over these responses."""
    src = "\n".join([_extract_js_function(_APP_JS, "sendNotice"),
                     _extract_js_function(_APP_JS, name, occurrence)])
    node = subprocess.run(
        ["node", "-e", _NODE_HARNESS, "--", src, f"{name}({args})", json.dumps(cases)],
        capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert node.returncode == 0, node.stderr
    return json.loads(node.stdout)


@requires_node
def test_sendNotice_itself_executed_over_the_matrix():
    """The decision, run rather than grepped. `sendNotice` is the one implementation all three
    callers consult, so this is where the wording and the classes are proved — and where the Python
    model above is checked against the shipped code."""
    harness = textwrap.dedent("""
        const [src, casesJson] = process.argv.slice(1);
        const sendNotice = new Function(src + "\\nreturn sendNotice;")();
        console.log(JSON.stringify(JSON.parse(casesJson).map((c) => sendNotice(c, "sent ✓"))));
    """)
    src = _extract_js_function(_APP_JS, "sendNotice")
    node = subprocess.run(
        ["node", "-e", harness, "--", src, json.dumps([row[1] for row in _MATRIX])],
        capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert node.returncode == 0, node.stderr
    for (name, body, suffix, cls), got in zip(_MATRIX, json.loads(node.stdout)):
        assert (got["msg"], got["cls"]) == ("sent ✓" + suffix, cls), name
        assert (got["msg"], got["cls"]) == _notice(body, "sent ✓"), (
            f"{name}: the Python replay no longer matches the shipped code")


@requires_node
@pytest.mark.parametrize("name,occurrence,label,call,base", _SITES,
                         ids=[f"{s[2]} ({s[0]}#{s[1]})" for s in _SITES])
def test_every_send_caller_reports_the_refusal(name, occurrence, label, call, base):
    """THE PROBE THE LAST PASS COULD NOT CROSS, NOW RUN AT EVERY SITE.

    `var skipped = (false && d.chat_history_skipped) || [];` satisfies every substring assertion —
    the field name is still there, the class choice is still there — and a lost turn then reports
    "sent ✓", which is the entire defect item 3 exists to fix. Executing catches it. So does a site
    that never learned to consult `sendNotice` at all, which is how two of these three shipped."""
    got = _run_in_node(name, occurrence, call, [{"body": row[1]} for row in _MATRIX])
    assert len(got) == len(_MATRIX), got
    for (case, body, suffix, cls), run in zip(_MATRIX, got):
        assert run["calls"], f"{label}: {case} — the operator was told nothing at all"
        assert run["calls"][-1] == [base + suffix, cls], (
            f"{label}: {case} — the operator was left looking at {run['calls'][-1]}")


@requires_node
def test_an_unreadable_body_is_still_a_send_failure_and_not_a_crash():
    """`.catch(() => ({}))` on the json parse — exercised rather than assumed, because a throw here
    would escape into the caller and take the composer with it."""
    for name, occurrence, label, call, _ in _SITES:
        [got] = _run_in_node(name, occurrence, call, [{"body_throws": True}])
        assert got["calls"][-1][1] == "bad", f"{label}: {got['calls']}"


def test_a_COMMENT_NAMING_the_endpoint_is_not_a_caller():
    """THE BUG THE SCAN SHIPPED WITH, KEPT AS A TEST. The first version matched `/send` in the
    comment above `sendNotice` and reported a fourth caller that does not exist — a red line for
    something nobody could go and fix. Prose is not code, offsets must survive the blanking, and a
    `//` inside a URL string is not a comment."""
    src = '  // posts to `/api/pane/{addr}/send`\n  function real() { fetch("/send"); }\n'
    blanked = _code_only(src)
    assert len(blanked) == len(src), "offsets no longer line up with the original"
    assert [m.start() for m in re.finditer(r"""/send["'`]""", blanked)] == [src.rindex("/send")]
    assert _code_only('const u = "http://x/send";') == 'const u = "http://x/send";'
    assert _code_only("a /* {} */ b") == "a          b"
    # THE SECOND GO. `esc()` does `.replace(/"/g, "&quot;")` — a REGEX. Reading its `"` as a string
    # opener swallowed the next 4,500 lines, so every comment after it stayed unblanked and the
    # scan reported `stateLabel` as a send caller. One regex literal, half the file mis-lexed.
    after = _code_only('x.replace(/"/g, "&quot;");\n  // `/api/pane/a/send`\n')
    assert "/send" not in after and '"&quot;"' in after, after
    assert _code_only("const half = total / 2; // z") == "const half = total / 2;     "


def test_the_extractor_FAILS_LOUDLY_when_there_is_nothing_to_execute():
    """A missing function must fail as an assertion naming the cause, not as a ValueError from
    `.index()` two frames down, and asking for an occurrence that does not exist must not silently
    return an earlier one. This is the guard on the instrument itself."""
    with pytest.raises(AssertionError, match="no longer defines"):
        _extract_js_function(_APP_JS, "sendToPaneXX")
    with pytest.raises(AssertionError, match="no longer defines"):
        _extract_js_function(_APP_JS, "sendToPane", 9)
    with pytest.raises(AssertionError, match="unbalanced"):
        _extract_js_function("async function f() { if (1) {", "f")


def test_the_shipped_source_still_READS_the_field():
    """Kept alongside the executed tests for the case node is absent. It is deliberately weak — it
    is the assertion `false && d.chat_history_skipped` walks through, and the assertion that passed
    while two of three callers were unfixed — so it now checks the ONE implementation rather than
    the file at large."""
    src = _extract_js_function(_APP_JS, "sendNotice")
    assert "d.chat_history_skipped" in src, "sendNotice no longer READS the field"
    assert "NOT saved to the transcript" in src and "transcript deferred" in src

"""Security audit 2026-11-14, item 3: markup built from card/disk/server data must never let that
data out of a text node or a fully quoted, scheme-checked attribute.

* static/train/spec.js ``mdRender``: the train card's Spec view. The old inline formatter chained
  regexes over the HTML it had already produced — the link rule emitted ``<a href="…">``, then a
  generic ``[..](..)`` rule ran over that output and could eat the closing quote. The card's proof
  input ``[x](http://a/[z](b) q) and [y](http://c/onmouseover=PAYLOAD//)`` rendered
  ``<a href="http://a/z and <a href="http://c/onmouseover=PAYLOAD//" …>`` — an attacker-named
  ``onmouseover`` attribute in the dashboard origin.
* static/pty_grid.js ``esc``: did not escape ``"`` but is used inside ``title="…"``.
* static/crew.js ``crewStatusHTML`` and templates/closed.html's crew history: crew.md frontmatter
  (status, crew_id, preset, engine, order, current_turn) reached innerHTML — and crew_id an inline
  ``onclick`` — unescaped.
* static/settings.js ``renderRules``: rule label/file/key/name/action unescaped.
* Same class, found sweeping: settings.js calibration table (CLI names), crew_prompt_boxes.js
  ``esc`` (no quote escaping, used in attributes), hologramchat_tab.js (an error message into a
  toast body that is innerHTML).

Every check here EXECUTES the page's own code in node (extracted from the shipped file) and parses
what it returns with a strict validator: every tag and attribute must be on the renderer's
allow-list, no attribute may be an event handler, every href must be http(s), and no ``<``, ``>``
or ``"`` may appear in a text run.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

# A strict HTML checker. It is deliberately simpler than a browser: anything it cannot parse as
# `<tag attr="value" bare>` with double-quoted, quote-free values is reported, so a renderer that
# passes it cannot be producing the ambiguous markup a browser would "repair" into new attributes.
_VALIDATOR_JS = r"""
const decode = (v) => v.replace(/&(amp|lt|gt|quot|#39);/g, (m, e) =>
  ({ amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'" }[e]));
function checkHtml(html, allowed) {
  const problems = [], anchors = [], attrsSeen = [];
  const TAG = /^<(\/?)([a-zA-Z][a-zA-Z0-9]*)((?:\s+[^\s"'<>\/=]+(?:="[^"]*")?)*)\s*>/;
  let k = 0;
  while (k < html.length) {
    const lt = html.indexOf("<", k);
    const text = html.slice(k, lt < 0 ? html.length : lt);
    if (/[<>"]/.test(text)) problems.push("raw markup char in a text run: " + JSON.stringify(text));
    if (/&(?!(amp|lt|gt|quot|#39);)/.test(text)) problems.push("bare & in a text run: " + JSON.stringify(text));
    if (lt < 0) break;
    const m = TAG.exec(html.slice(lt));
    if (!m) { problems.push("unparseable tag: " + JSON.stringify(html.slice(lt, lt + 80))); break; }
    const name = m[2].toLowerCase(), closing = m[1] === "/";
    const rules = allowed[name];
    if (!rules) problems.push("tag not on the allow-list: " + name);
    const attrs = [...m[3].matchAll(/\s+([^\s="]+)(?:="([^"]*)")?/g)].map((a) => [a[1].toLowerCase(), a[2]]);
    if (closing && attrs.length) problems.push("attributes on a closing tag: " + m[0]);
    for (const [a, v] of attrs) {
      attrsSeen.push([name, a, v == null ? null : decode(v)]);
      if (v != null && /[<>]/.test(v)) problems.push("raw < or > in " + name + "." + a + ": " + v);
      if (/^on/.test(a) && !(rules && rules[a] instanceof RegExp && v != null && rules[a].test(decode(v))))
        problems.push("event-handler attribute " + name + "." + a + "=" + JSON.stringify(v));
      const rule = rules && (rules[a] || (/^data-/.test(a) && rules["data-*"]));
      if (!rule) { problems.push("attribute not on the allow-list: " + name + "." + a); continue; }
      if (rule === "bare" && v != null) problems.push(name + "." + a + " must be a bare attribute");
      if (rule instanceof RegExp && (v == null || !rule.test(decode(v))))
        problems.push("bad value " + name + "." + a + "=" + JSON.stringify(v));
    }
    if (name === "a" && !closing) {
      const names = attrs.map((x) => x[0]).join(",");
      if (allowed.a && allowed.a.$order && names !== allowed.a.$order)
        problems.push("<a> attributes are not exactly " + allowed.a.$order + ": " + names);
      const href = attrs.find((x) => x[0] === "href");
      if (href) anchors.push(decode(href[1] || ""));
    }
    k = lt + m[0].length;
  }
  return { problems, anchors, attrs: attrsSeen };
}
"""

# what mdRender may emit (tdr-hN ids, the table wrapper, task checkboxes, web links)
_SPEC_ALLOWED_JS = r"""
const WEB = /^https?:\/\/[^\s"<>`\x00-\x1f\x7f]+$/i;
const ALLOWED = {
  p: {}, b: {}, i: {}, code: {}, pre: {}, blockquote: {}, ul: {}, ol: {}, hr: {},
  table: {}, tr: {}, th: {}, td: {},
  h1: { id: /^tdr-h\d+$/ }, h2: { id: /^tdr-h\d+$/ }, h3: { id: /^tdr-h\d+$/ }, h4: { id: /^tdr-h\d+$/ },
  div: { class: /^tdr-tbl$/ }, li: { class: /^task$/ },
  input: { type: /^checkbox$/, disabled: "bare", checked: "bare" },
  a: { href: WEB, target: /^_blank$/, rel: /^noopener$/, $order: "href,target,rel" },
};
const loadMdRender = (src) => { const a = src.indexOf("function mdRender(");
  return (0, eval)("(" + src.slice(a, src.indexOf("\n}\n", a) + 2) + ")"); };
"""


def _node(script: str, *args: str, stdin: str | None = None):
    out = subprocess.run([NODE, "-e", script, *args], input=stdin, capture_output=True,
                         text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


_SPEC_RUN = _VALIDATOR_JS + _SPEC_ALLOWED_JS + r"""
const fs = require("fs"); const mdRender = loadMdRender(fs.readFileSync(process.argv[1], "utf8"));
const inputs = JSON.parse(fs.readFileSync(0, "utf8"));
console.log(JSON.stringify(inputs.map((s) => {
  const html = mdRender(s).html; return Object.assign({ html }, checkHtml(html, ALLOWED));
})));
"""


def _spec(inputs: list[str]) -> list[dict]:
    return _node(_SPEC_RUN, str(ROOT / "static" / "train" / "spec.js"), stdin=json.dumps(inputs))


PROOF = "[x](http://a/[z](b) q) and [y](http://c/onmouseover=PAYLOAD//)"


def test_spec_proof_input_cannot_break_out_of_href():
    [r] = _spec([PROOF])
    assert r["problems"] == [], r
    # both links survive as links, each href fully quoted — "onmouseover=" is only URL text
    assert r["anchors"] == ["http://a/[z](b", "http://c/onmouseover=PAYLOAD//"], r
    assert not [a for a in r["attrs"] if a[1].startswith("on")], r
    assert r["html"] == (
        '<p><a href="http://a/[z](b" target="_blank" rel="noopener">x</a> q) and '
        '<a href="http://c/onmouseover=PAYLOAD//" target="_blank" rel="noopener">y</a></p>'), r


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "JAVASCRIPT:alert(1)", "JaVaScRiPt:alert(1)", " javascript:alert(1)",
    "\tjavascript:alert(1)", "java\tscript:alert(1)", "java\u0000script:alert(1)",
    "java&#x73;cript:alert(1)", "java&#115;cript:alert(1)", "javascript&colon;alert(1)",
    "jav​ascript:alert(1)", "javascript://%0aalert(1)", "data:text/html,<script>alert(1)</script>",
    "DATA:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==", "vbscript:msgbox", "http:javascript:alert(1)",
    "//evil.example/x", "file:///etc/passwd", "mailto:a@b.c", "docs/x.md", " https://ok.example/",
])
def test_spec_non_web_link_renders_as_text_only(url):
    for r in _spec([f"see [click me]({url}) now", f"# [click me]({url})", f"| [click me]({url}) |",
                    f"**[click me]({url})**", f"*[click me]({url})*", f"[![click me]({url})]({url})"]):
        assert r["problems"] == [], r
        assert r["anchors"] == [], r                # no <a> at all for a non-web target
        assert "click me" in r["html"], r


@pytest.mark.parametrize("src", [
    PROOF,
    '[x](http://a/"onmouseover="alert(1))', "[x](http://a/'onmouseover='alert(1))",
    '[x](http://a/" onmouseover="alert(1))', "[x](https://a/&quot;onmouseover=&quot;alert(1))",
    '[x"y](http://a/)', "[x'y](http://a/)", '[x" onmouseover="y](http://a/)', '[<img src=x onerror=alert(1)>](http://a/)',
    "[x](http://a/`y`)", "`[x](http://a/)`", "[`x`](http://a/)", "`<img src=x onerror=alert(1)>`",
    '`" onmouseover="alert(1)`', "``` not a fence ``` and `` ` ``", "`unterminated [x](http://a/",
    "[[a](http://x)](javascript:alert(1))", "[a [b](http://y)](http://x)", "[[[x]]](http://a/)",
    "[![i](http://img/)](http://link/)", "[![i](javascript:a)](http://link/)", "[![i](http://img/)](javascript:a)",
    "[`misaki[en]`](http://a/) [a[b]c](http://d/\"e)", "[x](http://a/]b) [y](http://c/[d)",
    "[x](http://a/[z](b) q) [y](http://c/x\" onmouseover=\"alert(1)//)",
    "**[a](http://x/**y)**", "*[a](http://x/*y)*", "**`x**`**", "*`*`*", "***[a](http://b)***",
    "**unterminated [a](http://b", "*unterminated [a](http://b/*", "[unterminated](http://a/",
    "<script>alert(1)</script>", "&lt;script&gt; & &amp; &#60;", "> [q](http://a/[b](c) d) [e](http://f/onclick=g//)",
    "# [h](http://a/[b](c) d) [e](http://f/onclick=g//)", "| [t](http://a/[b](c) d) | [e](http://f/onclick=g//) |",
    "- [ ] [l](http://a/[b](c) d) [e](http://f/onclick=g//)",
    "[x](http://a/<b>)", "[x](http://a/&quot;onx=1)", "[x](http://a/\u0000y)", "[x](http://a/ y)",
])
def test_spec_hostile_inline_markdown_stays_inert(src):
    [r] = _spec([src])
    assert r["problems"] == [], (src, r)
    assert all(h.lower().startswith(("http://", "https://")) for h in r["anchors"]), r
    assert not [h for h in r["anchors"] if any(c in h for c in "\"<>` ")], r


def test_spec_fuzzed_inline_markdown_never_emits_attacker_markup():
    """Random mixes of the characters every inline rule keys on. The old formatter fails this
    within a few hundred cases (its generic link rule re-ran over its own <a href> output)."""
    script = _VALIDATOR_JS + _SPEC_ALLOWED_JS + r"""
      const fs = require("fs"); const mdRender = loadMdRender(fs.readFileSync(process.argv[1], "utf8"));
      let seed = 20261114; const rnd = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648;
      const T = ["[", "]", "(", ")", "`", "*", "**", '"', "'", "<", ">", "&", "http://a/", "https://b/",
                 "javascript:", " ", "x", "onmouseover=", "q", "|", "#", "\\", "//", "&#x73;", "=", "\t", "!",
                 // link-shaped fragments, so nested / overlapping links and badges come up often
                 "[x](http://a/", "[z](b)", ") q", "[y](http://c/", "onmouseover=P//)", "](", "[x](javascript:",
                 "[![", "](http://i/)", "](javascript:x)"];
      const bad = [];
      for (let n = 0; n < 6000 && bad.length < 5; n++) {
        let s = ""; const len = 2 + Math.floor(rnd() * 24);
        for (let k = 0; k < len; k++) s += T[Math.floor(rnd() * T.length)];
        const html = mdRender(s).html, r = checkHtml(html, ALLOWED);
        if (r.problems.length) bad.push({ s, html, problems: r.problems });
      }
      console.log(JSON.stringify(bad));
    """
    bad = _node(script, str(ROOT / "static" / "train" / "spec.js"))
    assert bad == [], bad


def test_spec_normal_markdown_renders_exactly_as_before():
    sample = ("# Title\n\nSome **bold** and *it* and `code` and [link](https://example.com/a?b=1&c=2).\n\n"
              "- item one\n- [x] done task\n- [ ] open task\n\n1. first\n2. second\n\n> quote **b**\n\n"
              "| a | b |\n|---|---|\n| `1` | [x](http://h/) |\n\n```\n<raw> & code\n```\n\n---\n"
              "[rel](docs/x.md) stays text, so does [js](javascript:alert(1)).\n## Sub *heading*\n\n"
              "It's the operator's ***card***, 5 * 3 and snake_case.")
    [r] = _spec([sample])
    assert r["problems"] == [], r
    # byte-for-byte the output of the pre-fix formatter for benign markdown
    assert r["html"] == (
        '<h1 id="tdr-h0">Title</h1><p>Some <b>bold</b> and <i>it</i> and <code>code</code> and '
        '<a href="https://example.com/a?b=1&amp;c=2" target="_blank" rel="noopener">link</a>.</p>'
        '<ul><li>item one</li><li class="task"><input type="checkbox" disabled checked>done task</li>'
        '<li class="task"><input type="checkbox" disabled>open task</li></ul><ol><li>first</li>'
        '<li>second</li></ol><blockquote>quote <b>b</b></blockquote><div class="tdr-tbl"><table>'
        '<tr><th>a</th><th>b</th></tr><tr><td><code>1</code></td><td><a href="http://h/" '
        'target="_blank" rel="noopener">x</a></td></tr></table></div><pre><code>&lt;raw&gt; &amp; '
        'code</code></pre><hr><p>rel stays text, so does js).</p><h2 id="tdr-h1">Sub <i>heading</i></h2>'
        "<p>It's the operator's <i><b>card</b></i>, 5 * 3 and snake_case.</p>")


# The pre-fix inline formatter, verbatim from the base commit, spliced into the CURRENT mdRender in
# place of the new tokenizer (the block parser around it did not change). On markdown the old chain
# handled correctly, the two must agree byte for byte.
_OLD_INLINE = r'''  var esc = function (s) { return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); };
  var inline = function (s) {
    return esc(s).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
      .replace(/(^|[^*\w])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>")
      .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1");
  };
'''

_BENIGN = [
    "Plain text with an ampersand & a <tag> and \"quotes\" and 'single' ones.",
    "**Bold** then *italic* then `code` then [web](https://example.com/p?q=1&r=2#frag).",
    "**bold [link](http://a.example/x)** and *italic [l](https://b.example/)* and [**b**](http://c/)",
    "[x](http://h/) [y](https://h/a_(b) with a ) after, [rel](./a.md) and [anchor](#sec) as text",
    "a*b*c and 2 * 3 * 4 and *a* *b* and *a**b* and **a** **b** and ***both*** and **a*b**",
    "*it with `code` inside* and **bold with `code`** and `code` *after*",
    "- [x] done **now**\n- [ ] open *later*\n  continued line\n1. one\n2. [two](http://two/)",
    "> quoted *text* with [a](http://q/) and **b**\n> second line",
    "# H1 *x*\n## H2 `y`\n### H3 [z](http://z/)\n#### H4 **w**",
    "| h1 | h2 |\n|:--|--:|\n| *a* | `b` |\n| [c](http://c/) | **d** |",
    "```\n**not bold** [not](http://link/)\n```\nafter",
    "---\n***\ntext",
    "It's a card's spec — don't touch the operator's `x`; use HTTP://UPPER.example/ as text.",
]


def test_spec_matches_the_pre_fix_formatter_on_benign_markdown():
    script = r"""
      const fs = require("fs"); const src = fs.readFileSync(process.argv[1], "utf8");
      const a = src.indexOf("function mdRender("), cur = src.slice(a, src.indexOf("\n}\n", a) + 2);
      const s0 = cur.indexOf("  var esc = function (s)"), s1 = cur.indexOf("  while (i < lines.length) {");
      if (s0 < 0 || s1 < 0) throw new Error("mdRender layout changed");
      const NEW = (0, eval)("(" + cur + ")");
      const OLD = (0, eval)("(" + cur.slice(0, s0) + process.argv[2] + cur.slice(s1) + ")");
      const docs = JSON.parse(fs.readFileSync(0, "utf8"));
      console.log(JSON.stringify(docs.map((d) => [OLD(d).html, NEW(d).html])));
    """
    out = _node(script, str(ROOT / "static" / "train" / "spec.js"), _OLD_INLINE, stdin=json.dumps(_BENIGN))
    for doc, (old, new) in zip(_BENIGN, out):
        assert new == old, doc


def test_spec_drops_the_old_chains_reprocessing_of_code_and_generated_html():
    """Where the old chain was itself wrong, the tokenizer is deliberately different: `code` stays
    literal (the old rules italicised `crew.*` … `observatory.*` across two code spans), and a
    badge link keeps its own href instead of the generic rule eating the outer link."""
    r = _spec(["no `crew.*` imports; `observatory.*` allowed", "[![CI](https://img/b.svg)](https://ci/)",
               "[`misaki[en]`](https://github.com/x)"])
    assert r[0]["html"] == "<p>no <code>crew.*</code> imports; <code>observatory.*</code> allowed</p>"
    assert r[1]["html"] == '<p><a href="https://ci/" target="_blank" rel="noopener">!CI</a></p>'
    assert r[2]["html"] == ('<p><a href="https://github.com/x" target="_blank" rel="noopener">'
                            "<code>misaki[en]</code></a></p>")


# ---- pty_grid.js: esc() is used inside title="…" -------------------------------------------

_PTY_RUN = _VALIDATOR_JS + r"""
const fs = require("fs"); const src = fs.readFileSync(process.argv[1], "utf8");
const a = src.indexOf("function esc("); (0, eval)(src.slice(a, src.indexOf("\n", a)));
// makeTile() itself, run against a fake document: the tile header is built from ptyd session data
const m = src.indexOf("function makeTile("); const body = src.slice(m, src.indexOf("\n}\n", m) + 2);
const tile = { innerHTML: "" };
global.document = { createElement: () => tile };
global.$ = () => ({ appendChild() {} });
global.setKind = () => { throw new Error("stop after the header"); };
(0, eval)(body);
const s = { session: 'x" onmouseover="alert(1)', pane_id: "a' autofocus onfocus='alert(2)", alive: true };
try { makeTile(s); } catch (e) { if (!/stop after the header/.test(e.message)) throw e; }
const html = tile.innerHTML.replace(/\s+/g, " ");
console.log(JSON.stringify(Object.assign({ esc: esc(`<>&"'`), html }, checkHtml(html, {
  div: { class: /^(hd|tile|term)$/ }, span: { class: /^(num|dot alive|dot dead|name|kind|sid|crew|train|pair|spacer)$/, title: /./ },
  button: { "data-*": /^(scroll|esc|stop|kill)$/, title: /./, class: /^danger$/ } }))));
"""


def test_pty_grid_tile_header_escapes_session_name_inside_title():
    r = _node(_PTY_RUN, str(ROOT / "static" / "pty_grid.js"))
    assert r["esc"] == "&lt;&gt;&amp;&quot;&#39;", r
    assert r["problems"] == [], r
    titles = [a[2] for a in r["attrs"] if a[0] == "span" and a[1] == "title"]
    assert "x\" onmouseover=\"alert(1) — terminal a' autofocus onfocus='alert(2)" in titles, r["attrs"]


# ---- crew.js: crewStatusHTML renders crew.md frontmatter -----------------------------------

_HOSTILE = {
    "crew_id": "x');alert(1);//\" onmouseover=\"alert(2)",
    "status": "blocked",
    "preset": "<img src=x onerror=alert(3)>",
    "engine": "A\" autofocus onfocus=\"alert(4)",
    "order": ["CO", "<svg onload=alert(5)>", "AU' x='1"],
    "current_turn": "<b onclick=alert(6)>",
    "goal": "<script>alert(7)</script>",
}

_CREW_ALLOWED_JS = r"""
const ALLOWED = {
  div: { class: /^[\w -]*$/, title: /./, style: /^color:var\(--bad\)$/ },
  span: { class: /^[\w -]*$/, style: /^(margin-left:auto|background:#[0-9a-f]{6}|color:#[0-9a-f]{6})$/i },
  b: {}, button: { class: /^[\w -]*$/, "data-*": /./ },
  img: { class: /^bot-img$/, src: /./, onerror: /^this\.style\.opacity=\.3$/ },
};
"""

_CREW_LOAD_JS = r"""
const fs = require("fs"); const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (n) => { const a = src.indexOf("function " + n + "("); if (a < 0) throw new Error("no " + n);
  const line = src.slice(a, src.indexOf("\n", a));        // a one-line function ends on its own line
  if (line.split("{").length === line.split("}").length) return line;
  return src.slice(a, src.indexOf("\n  }\n", a) + 4); };
const vars = (n) => { const a = src.indexOf("var " + n + " ="); return src.slice(a, src.indexOf(";\n", a) + 2); };
global.window = {}; global.localStorage = { getItem: () => null, setItem: () => {} };
(0, eval)("var robots = [], livePanesNow = {}; var LOGMODE_KEY = 'k';\n" + vars("ROLE_TOKENS") + vars("ROLE_COL") +
  ["esc", "roleTok", "numFor", "stillBot", "crewLiveAgents", "verdictsFromLog", "cap", "relTime", "parseLog",
   "transcriptHTML", "logMode", "activityHTML", "crewStatusHTML"].map(grab).join("\n"));
window.PaneNum = { numFor: () => 1 };
const detail = { aboard: {}, missing: ["<img src=x onerror=alert(8)>"],
  log_tail: ["[2026-11-14T10:00:00] <i>n</i> (<b>r</b>): DECISION: PASS <img src=x onerror=alert(9)>"] };
"""

_CREW_RUN = _VALIDATOR_JS + _CREW_ALLOWED_JS + _CREW_LOAD_JS + r"""
const st = JSON.parse(process.argv[2]);
st.roles = { CO: { pane_id: "p1" } }; livePanesNow.p1 = 1;
const out = {};
for (const status of ["blocked", "running", "done", st.status]) {
  for (const mode of ["transcript", "raw"]) {
    localStorage.getItem = () => mode;
    const html = crewStatusHTML(Object.assign({}, st, { status }), detail);
    out[status + "/" + mode] = Object.assign({ html }, checkHtml(html, ALLOWED));
  }
}
console.log(JSON.stringify(out));
"""


@pytest.mark.parametrize("status", ["blocked", "running\" onmouseover=\"alert(0)"])
def test_crew_status_html_escapes_frontmatter_and_has_no_inline_handlers(status):
    st = dict(_HOSTILE, status=status)
    out = _node(_CREW_RUN, str(ROOT / "static" / "crew.js"), json.dumps(st))
    for name, r in out.items():
        assert r["problems"] == [], (name, r)
        # every action button carries the crew id as DATA (getAttribute returns it verbatim)
        acts = [a for a in r["attrs"] if a[0] == "button" and a[1] == "data-crew-id"]
        if name.split("/")[0] in ("blocked", "running", "done"):
            assert acts and all(a[2] == _HOSTILE["crew_id"] for a in acts), (name, r["attrs"])
    assert "Resume" in out["blocked/transcript"]["html"] and "Abort" in out["running/transcript"]["html"]


# The rendered card's buttons, clicked through the page's own delegated listener: the crew id read
# back from the DOM attribute must reach the API as ONE encoded path segment.
_CREW_CLICK_RUN = _VALIDATOR_JS + _CREW_ALLOWED_JS + _CREW_LOAD_JS + r"""
const calls = [], listeners = [];
(0, eval)("function api(m, p, b) { calls.push([m, p]); return Promise.resolve({ ok: true }); }\nfunction pollStatus() {}\n"
  + src.slice(src.indexOf("  window.__crewAbort = function"), src.indexOf("  // ---- activity: Transcript")));
global.document = { addEventListener: (t, fn) => { if (t === "click") listeners.push(fn); } };
const d0 = src.indexOf("    var CREW_ACTS"), d1 = src.indexOf("    // activity Transcript|Raw toggle");
if (d0 < 0 || d1 < 0) throw new Error("no delegated crew-action listener");
(0, eval)(src.slice(d0, d1));
const st = JSON.parse(process.argv[2]); st.roles = { CO: { pane_id: "p1" } }; livePanesNow.p1 = 1;
const clicked = [];
for (const status of ["blocked", "done", "running"]) {
  const r = checkHtml(crewStatusHTML(Object.assign({}, st, { status }), detail), ALLOWED);
  // rebuild each <button>'s attribute map exactly as a browser would expose it to getAttribute
  const buttons = []; let cur = null;
  for (const [tag, a, v] of r.attrs) if (tag === "button") {
    if (a === "class") { cur = {}; buttons.push(cur); }
    cur[a] = v;
  }
  for (const b of buttons) if (b["data-crew-act"]) {
    clicked.push(b["data-crew-act"]);
    const el = { getAttribute: (n) => (n in b ? b[n] : null) };
    listeners.forEach((fn) => fn({ target: { closest: (sel) => (sel === "[data-crew-act]" ? el : null) } }));
  }
}
console.log(JSON.stringify({ clicked, calls }));
"""


def test_crew_action_buttons_dispatch_through_the_delegated_listener_with_an_encoded_id():
    out = _node(_CREW_CLICK_RUN, str(ROOT / "static" / "crew.js"), json.dumps(_HOSTILE))
    enc = "x')%3Balert(1)%3B%2F%2F%22%20onmouseover%3D%22alert(2)"   # encodeURIComponent(crew_id)
    assert out["clicked"] == ["resume", "close", "close", "abort"], out
    assert out["calls"] == [["POST", f"/api/crew/{enc}/resume"], ["POST", f"/api/crew/{enc}/close"],
                            ["POST", f"/api/crew/{enc}/close"], ["POST", f"/api/crew/{enc}/abort"]], out


def test_crew_js_no_inline_handler_or_raw_crew_id_in_a_url():
    src = (ROOT / "static" / "crew.js").read_text(encoding="utf-8")
    body = src.split("function crewStatusHTML(", 1)[1].split("\n  }\n", 1)[0]
    assert "onclick" not in body
    # the status poll fetches each listed crew's detail by its frontmatter id: one encoded segment
    assert 'api("GET", "/api/crew/" + encodeURIComponent(c.crew_id), null)' in src
    assert 'api("GET", "/api/crew/" + c.crew_id' not in src


# ---- closed.html: the crew history list ---------------------------------------------------

_CLOSED_RUN = _VALIDATOR_JS + r"""
const fs = require("fs"); const page = fs.readFileSync(process.argv[1], "utf8");
const start = page.indexOf("// Crew history: finished crews");
const block = page.slice(page.lastIndexOf("<script>", start) + 8, page.indexOf("</script>", start));
const crew = JSON.parse(process.argv[2]);
const ALLOWED = { div: { class: /^ch-row( sel)?$/, "data-*": /./ }, b: {},
  span: { class: /^(hint|statusbadge sb-[\w-]*)$/, style: /^margin-left:auto$/ } };
// the row the page wires its onclick on: data-id read back from the rendered HTML, as a browser would
const rows = [];
const list = { innerHTML: "", querySelectorAll() {
  const id = (checkHtml(this.innerHTML, ALLOWED).attrs.find((a) => a[0] === "div" && a[1] === "data-id") || [])[2];
  const row = { getAttribute: (n) => (n === "data-id" ? id : null) }; rows.push(row); return [row]; } };
const boxes = { "ch-list": list, "ch-log": { textContent: "" } };
global.document = { getElementById: (id) => boxes[id] };
global.setInterval = () => 0;
const fetched = [];
global.fetch = (p) => { fetched.push(p); return Promise.resolve({ json: () => Promise.resolve({ crews: [crew], log_tail: [] }) }); };
(0, eval)(block);
setTimeout(() => {
  const html = list.innerHTML, r = checkHtml(html, ALLOWED);
  if (rows[0] && rows[0].onclick) rows[0].onclick();
  setTimeout(() => {
    console.log(JSON.stringify(Object.assign({ html, fetched }, r)));
    process.exit(0);   // the page's awaited 8 s poll (capacity card 2) would keep node alive
  }, 30);
}, 30);
"""


def test_closed_page_crew_history_escapes_frontmatter():
    crew = dict(_HOSTILE, status="done")
    r = _node(_CLOSED_RUN, str(ROOT / "templates" / "closed.html"), json.dumps(crew))
    assert r["problems"] == [], r
    assert ["div", "data-id", _HOSTILE["crew_id"]] in r["attrs"], r["attrs"]
    crew2 = dict(_HOSTILE, status="done", preset="\" onmouseover=\"alert(1)", goal=None, order=["<x>", "y\""])
    r2 = _node(_CLOSED_RUN, str(ROOT / "templates" / "closed.html"), json.dumps(crew2))
    assert r2["problems"] == [], r2


def test_closed_page_crew_log_request_encodes_the_id():
    crew = dict(_HOSTILE, status="done")
    r = _node(_CLOSED_RUN, str(ROOT / "templates" / "closed.html"), json.dumps(crew))
    enc = "x')%3Balert(1)%3B%2F%2F%22%20onmouseover%3D%22alert(2)"
    assert f"/api/crew/{enc}" in r["fetched"], r["fetched"]


# ---- settings.js: the Loop Engine rules pane ---------------------------------------------

_SETTINGS_GRAB = r"""
const fs = require("fs"); const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (n) => { const a = src.indexOf("function " + n + "("); if (a < 0) throw new Error("no " + n);
  const line = src.slice(a, src.indexOf("\n", a));        // a one-line function ends on its own line
  if (line.split("{").length === line.split("}").length) return line;
  return src.slice(a, src.indexOf("\n  }\n", a) + 4); };
"""

_SETTINGS_RUN = _VALIDATOR_JS + _SETTINGS_GRAB + r"""
const host = { attrs: {}, innerHTML: "", setAttribute(k, v) { this.attrs[k] = v; } };
global.el = () => host;
(0, eval)(["escHtml", "ruleActionLabel", "renderRules"].map(grab).join("\n"));
const X = (n) => '<img src=x onerror=alert(' + n + ')>" onmouseover="alert(' + n + ")' x='";
renderRules({ total: X(0), revision: X(1), buckets: [{ label: X(2), file: X(3), key: X(4), rules: [
  { name: X(5), enabled: true, action: X(6), retry_schedule: [X(7)], safety_buffer_minutes: X(8), sends: true,
    match: [X(9)] },
  { name: X(10), enabled: false, action: "notify", match: [] }] }] });
const html = host.innerHTML;
console.log(JSON.stringify(Object.assign({ html, X5: X(5), X4: X(4), X9: X(9) }, checkHtml(html, {
  p: { class: /^hint$/ }, h3: { class: /^le-rules-bucket$/ }, code: {}, strong: {}, ul: { class: /^le-rule-patterns$/ },
  li: {}, div: { class: /^le-rule(-off| le-rule-off|-head)?$/, "data-*": /./ },
  span: { class: /^le-state( le-sends)?$/ }, button: { type: /^button$/, class: /^le-btn$/, "data-*": /./ } }))));
"""


def test_settings_rules_pane_escapes_every_rule_field():
    r = _node(_SETTINGS_RUN, str(ROOT / "static" / "settings.js"))
    assert r["problems"] == [], r
    # the delegated handler reads data-rule / data-bucket / data-pattern back verbatim
    data = {(a[1], a[2]) for a in r["attrs"] if a[1].startswith("data-")}
    assert ("data-rule", r["X5"]) in data and ("data-bucket", r["X4"]) in data
    assert ("data-pattern", r["X9"]) in data


# ---- same class, found by the sweep: settings.js calibration table ------------------------
# Agent names and calibrated_at come from the train's agent_config store (filled by calibration
# probes that read CLI screens); they reached innerHTML and a data-agent attribute unescaped.

_CTC_RUN = _VALIDATOR_JS + _SETTINGS_GRAB + r"""
const tbody = { innerHTML: "", querySelectorAll: () => [] };
global.el = () => tbody;
(0, eval)(["ctcEsc", "ctcPills", "ctcFreeSet", "ctcFavSet", "ctcSummary", "ctcRender"].map(grab).join("\n"));
const X = '<img src=x onerror=alert(1)>" onmouseover="alert(2)';
ctcRender({ [X]: { calibrated_at: X, models: [X], efforts: [X] } });
console.log(JSON.stringify(Object.assign({ X, html: tbody.innerHTML }, checkHtml(tbody.innerHTML, {
  tr: {}, td: { colspan: /^\d+$/, class: /./ }, span: { class: /^[\w -]+$/, hidden: "bare" },
  button: { type: /^button$/, class: /^[\w -]+$/, "data-*": /./, "aria-pressed": /^(true|false)$/, title: /./ } }))));
"""


def test_settings_calibration_table_escapes_agent_names():
    r = _node(_CTC_RUN, str(ROOT / "static" / "settings.js"))
    assert r["problems"] == [], r
    assert ["button", "data-agent", r["X"]] in r["attrs"], r["attrs"]


# ---- same class, found by the sweep: crew_prompt_boxes.js esc() inside attributes ---------

def test_crew_prompt_boxes_esc_covers_quoted_attributes():
    script = r"""
      const fs = require("fs"); const src = fs.readFileSync(process.argv[1], "utf8");
      const a = src.indexOf("function esc("); (0, eval)(src.slice(a, src.indexOf("\n", a)));
      console.log(JSON.stringify(esc(`<>&"'`)));
    """
    assert _node(script, str(ROOT / "static" / "crew_prompt_boxes.js")) == "&lt;&gt;&amp;&quot;&#39;"
    src = (ROOT / "static" / "crew_prompt_boxes.js").read_text(encoding="utf-8")
    assert "aria-controls=\"' + esc(bodyId)" in src and "id=\"' + esc(bodyId)" in src


# ---- same class, found by the sweep: hologramchat_tab.js error text into an HTML toast ----

_HOLO_RUN = _VALIDATOR_JS + r"""
const fs = require("fs"); const src = fs.readFileSync(process.argv[1], "utf8");
function mk(tag) { return { tag, children: [], attrs: {}, style: {}, dataset: {}, q: {}, innerHTML: "", textContent: "",
  setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k]; },
  appendChild(c) { this.children.push(c); return c; }, addEventListener() {}, remove() {}, focus() {},
  querySelector(sel) { return this.q[sel] || (this.q[sel] = mk(sel)); } }; }
global.window = global;
global.document = { head: mk("head"), body: mk("body"), createElement: mk, getElementById: () => null,
                    addEventListener() {}, dispatchEvent() {}, currentScript: null };
global.location = { href: "" };
const PAYLOAD = "<img src=x onerror=alert(1)> <b>x</b> & co";
global.fetch = () => Promise.reject(new Error(PAYLOAD));
(0, eval)(src);
window.hologramchatActivate("station");
setTimeout(() => {
  const toast = document.body.children[0];
  const html = toast.q[".hc-t-body"].innerHTML;
  console.log(JSON.stringify(Object.assign({ html, state: toast.dataset.state }, checkHtml(html, {}))));
}, 50);
"""


def test_hologramchat_status_error_reaches_the_toast_as_text():
    r = _node(_HOLO_RUN, str(ROOT / "static" / "hologramchat_tab.js"))
    assert r["state"] == "bad", r
    assert r["problems"] == [], r
    assert r["html"] == "&lt;img src=x onerror=alert(1)&gt; &lt;b&gt;x&lt;/b&gt; &amp; co", r

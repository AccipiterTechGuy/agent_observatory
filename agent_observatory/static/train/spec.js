/* train/spec.js — 📄 specs: the Markdown formatter, the drawer's read-only Spec tab, and the
 * ✏️ DESIGNING editor (format tools, soft-wrapped editing, autosave whose local draft a failed
 * save never loses).
 */

import { el, lsGet, lsSet, post, STATE, toast } from "./core.js";
import { compSummary, repoRow, shortRow } from "./loadout.js";
import { refresh } from "./board.js";
import { cardLane, laneCount } from "./lanes.js";
import { fullBtn, hidePop, pop, popEl, renderDrawer, showPop } from "./drawer.js";

// ---- Spec tab: the card's markdown, read-only ----------------------------------------------
function mdRender(src) {
  var lines = String(src || "").replace(/\r/g, "").split("\n"), out = [], heads = [], i = 0;
  var esc = function (s) { return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); };
  // Inline markdown is TOKENISED left to right over the SOURCE text, never regex-replaced over HTML
  // it already produced. The old chain ran a generic [..](..) rule over its own <a href="…"> output
  // and could eat the closing quote: `[x](http://a/[z](b) q) and [y](http://c/onmouseover=…)` came
  // out as an attacker-named attribute (security audit 2026-11-14, item 3). Now every source
  // character lands in exactly one esc()'d text run or in one double-quoted href that is a plain
  // http(s) URL; any other link target (javascript:, data:, relative, …) renders its label only.
  // `code` is literal; **bold** and *italic* match the old rules (no * inside bold; an italic is
  // closed by the first * outside a code span, bold or link). All attributes are double-quoted,
  // so esc() leaves ' alone and benign markdown renders byte-for-byte as it did.
  var WEB_URL = /^https?:\/\/[^\s"<>`\x00-\x1f\x7f]+$/i;
  // [label](target): the label is balanced one level deep ([![alt](img)](link) badges) or, as
  // before, any run without "]"; the target stops at the first ")"
  var LINK_AT = /\[((?:[^\[\]]|\[[^\[\]]*\])+|[^\]]+)\]\(([^)]*)\)/y;
  var linkAt = function (s, k) { if (s.charAt(k) !== "[") return null; LINK_AT.lastIndex = k; return LINK_AT.exec(s); };
  // each *End returns the index just past the span that starts at k, or -1
  var codeEnd = function (s, k) { var j = s.charAt(k) === "`" ? s.indexOf("`", k + 1) : -1; return j > k + 1 ? j + 1 : -1; };
  var boldEnd = function (s, k) {
    var j = s.charAt(k) === "*" && s.charAt(k + 1) === "*" ? s.indexOf("*", k + 2) : -1;
    return j > k + 2 && s.charAt(j + 1) === "*" ? j + 2 : -1;
  };
  var italicClose = function (s, k) {           // the * that closes an italic opened at k, or -1
    for (var j = k + 1, e, m; j < s.length; j++) {
      if ((e = codeEnd(s, j)) > 0 || (e = boldEnd(s, j)) > 0) { j = e - 1; continue; }
      if ((m = linkAt(s, j))) { j += m[0].length - 1; continue; }
      if (s.charAt(j) === "*") return j > k + 1 ? j : -1;
    }
    return -1;
  };
  var inline = function (s, inLink) {             // inLink: inside an <a>, so a nested link is its label
    var o = "", t = "", last = "", k = 0, e, m, c;
    var flush = function () { o += esc(t); t = ""; };
    while (k < s.length) {
      c = s.charAt(k);
      if ((e = codeEnd(s, k)) > 0) {                                     // `code`
        flush(); o += "<code>" + esc(s.slice(k + 1, e - 1)) + "</code>"; last = ">";
      } else if ((e = boldEnd(s, k)) > 0) {                              // **bold**
        flush(); o += "<b>" + inline(s.slice(k + 2, e - 2), inLink) + "</b>"; last = ">";
      } else if (c === "*" && !/[*\w]/.test(last) && (/[^*\s]/.test(s.charAt(k + 1)) || boldEnd(s, k + 1) > 0)
                 && (e = italicClose(s, k)) > 0) {                       // *italic* (also ***both***)
        flush(); o += "<i>" + inline(s.slice(k + 1, e), inLink) + "</i>"; e++; last = "*";
      } else if ((m = linkAt(s, k))) {                                   // [label](url)
        flush(); e = k + m[0].length; last = ">";
        o += !inLink && WEB_URL.test(m[2])
          ? '<a href="' + esc(m[2]) + '" target="_blank" rel="noopener">' + inline(m[1], true) + "</a>"
          : inline(m[1], inLink);
      } else { t += c; last = c; e = k + 1; }
      k = e;
    }
    flush();
    return o;
  };
  while (i < lines.length) {
    var l = lines[i], m;
    if (/^```/.test(l)) {
      var buf = []; i++;
      while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]);
      i++; out.push("<pre><code>" + esc(buf.join("\n")) + "</code></pre>"); continue;
    }
    if (/^\s*(---|\*\*\*)\s*$/.test(l)) { out.push("<hr>"); i++; continue; }
    if (/^>\s?/.test(l)) {
      var q = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) q.push(lines[i++].replace(/^>\s?/, ""));
      out.push("<blockquote>" + inline(q.join(" ")) + "</blockquote>"); continue;
    }
    if ((m = l.match(/^(#{1,4})\s+(.*)/))) {
      var id = "tdr-h" + heads.length;
      heads.push({ id: id, lvl: m[1].length, text: m[2].replace(/[`*]/g, "") });
      out.push("<h" + m[1].length + ' id="' + id + '">' + inline(m[2]) + "</h" + m[1].length + ">"); i++; continue;
    }
    if (/^\s*\|/.test(l)) {
      var rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(lines[i++]);
      out.push('<div class="tdr-tbl"><table>' + rows.filter(function (r) { return !/^\s*\|[\s:|-]+\|\s*$/.test(r); })
        .map(function (r, k) {
          var t = k ? "td" : "th";
          return "<tr>" + r.trim().replace(/^\||\|$/g, "").split("|").map(function (x) {
            return "<" + t + ">" + inline(x.trim()) + "</" + t + ">";
          }).join("") + "</tr>";
        }).join("") + "</table></div>");
      continue;
    }
    if (/^\s*([-*]|\d+\.)\s+/.test(l)) {
      var ord = /^\s*\d+\./.test(l), items = [];
      while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) {
        var it = lines[i++].replace(/^\s*([-*]|\d+\.)\s+/, "");
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !/^\s*([-*]|\d+\.)\s+/.test(lines[i])) it += " " + lines[i++].trim();
        var tk = it.match(/^\[( |x)\]\s+(.*)/i);
        items.push(tk ? '<li class="task"><input type="checkbox" disabled' + (tk[1].toLowerCase() === "x" ? " checked" : "")
          + ">" + inline(tk[2]) + "</li>" : "<li>" + inline(it) + "</li>");
      }
      out.push((ord ? "<ol>" : "<ul>") + items.join("") + (ord ? "</ol>" : "</ul>")); continue;
    }
    if (!l.trim()) { i++; continue; }
    var para = [l]; i++;
    while (i < lines.length && lines[i].trim() && !/^(#{1,4}\s|```|>|\s*\||\s*([-*]|\d+\.)\s|\s*(---|\*\*\*)\s*$)/.test(lines[i])) para.push(lines[i++]);
    out.push("<p>" + inline(para.join(" ")) + "</p>");
  }
  return { html: out.join(""), heads: heads };
}
export function specTab(card) {
  var box = el("div");
  var spec = card.spec || "";
  if (!spec.trim()) { box.appendChild(el("div", "tdr-empty", "This card has no spec yet.")); return box; }
  var r = mdRender(spec);
  var bar = el("div", "tdr-bar");
  bar.appendChild(el("span", "ty-note", (spec.length / 1000).toFixed(1) + "k characters · read-only (sealed — pull it back to Loadout to edit)"));
  var sp = el("div", "tdr-bar-r");
  var copy = el("button", "tdr-tiny", "Copy");          // copies the spec's own text (markdown)
  copy.type = "button";
  copy.addEventListener("click", function () {
    var ok = function () { copy.textContent = "Copied"; setTimeout(function () { copy.textContent = "Copy"; }, 1400); };
    try { navigator.clipboard.writeText(spec).then(ok, function () { toast("Copy failed — select the text instead"); }); }
    catch (_) { toast("Copy failed — select the text instead"); }
  });
  sp.appendChild(copy);
  bar.appendChild(sp);
  box.appendChild(bar);
  var body = el("div", "tdr-md");
  body.innerHTML = r.html;                               // mdRender escapes every text run
  var heads = r.heads.filter(function (x) { return x.lvl <= 3; });
  if (heads.length > 2) {
    var sel = el("select", "tdr-jump");
    sel.setAttribute("aria-label", "Jump to a section of the spec");
    sel.appendChild(new Option("Jump to section…", ""));
    heads.forEach(function (x) { sel.appendChild(new Option(new Array(x.lvl).join("  ") + x.text, x.id)); });
    sel.addEventListener("change", function () {
      var t = sel.value && body.querySelector("#" + sel.value);
      if (t) t.scrollIntoView({ block: "start" });
    });
    box.appendChild(sel);
  }
  box.appendChild(body);
  return box;
}

// ---- ✏️ DESIGNING: the spec tile on the card + writing it in the drawer --------------------
// The card no longer carries a text box: its 📄 Spec tile (the spec's own title + size) opens
// the drawer, which holds the title, short name, 📁 where it builds, and the spec — Formatted
// to read, ✎ Edit to write (format tools write plain Markdown, the format the agents read).
export function specTile(card) {
  var spec = card.spec || "", empty = !spec.trim();
  var r = empty ? null : mdRender(spec);
  var b = el("button", "tc-spectile" + (empty ? " empty" : ""));
  b.type = "button";
  b.appendChild(el("span", "doc"));
  // just "Spec" — the card's title above already names it (its own heading would say it twice)
  b.appendChild(el("span", "nm", empty ? "Write the spec" : "Spec"));
  b.appendChild(el("span", "go", "⤢"));
  var sub = empty ? "nothing written yet" : (spec.length / 1000).toFixed(1) + "k · " + r.heads.length + " sections";
  var d = readDraft(card.slug);
  if (d && d.text !== spec) sub = "unsaved draft — open to restore";
  b.appendChild(el("span", "sub" + (d && d.text !== spec ? " warn" : ""), sub));
  b.setAttribute("aria-label", (empty ? "Write the spec of " : "Open the spec of ") + card.title);
  b.addEventListener("click", function (e) {
    e.stopPropagation();
    if (card.status !== "designing") { showPop(card, cardLane(card, laneCount()), null, b, true, e.detail === 0, "spec"); return; }
    showPop(card, 1, null, b, true, e.detail === 0, empty ? "edit" : "read");
  });
  return b;
}
export function repoLine(card) {
  var row = el("button", "tc-repoline" + (card.repo_path ? "" : " none"));
  row.type = "button";
  row.appendChild(el("span", null, "📁"));
  row.appendChild(el("span", "p", card.repo_path || "where it builds: not set"));
  row.title = card.repo_path ? "Where the crew builds" : "Set where it builds (needed before sealing)";
  row.addEventListener("click", function (e) { e.stopPropagation(); showPop(card, cardLane(card, laneCount()), null, row, true, e.detail === 0, "read"); });
  return row;
}

// ✎ SAFE SAVING of a spec being written. Autosave (default ON; the switch is remembered in this
// browser) saves 1.5 s after typing stops and when the editor is left; OFF shows a Save button.
// Either way: Ctrl+S saves now; every keystroke is ALSO kept as a local draft until the server
// confirms the save, so a crash, reload or failed save loses nothing (reopening the card offers
// it back); a failed save says so and offers Retry; leaving the page with unsaved text warns.
export var SPEC = { slug: null, text: "", dirty: false, busy: false, msg: "", err: false, timer: null };
export function autosaveOn() { return lsGet("train.specAutosave") !== "off"; }
function readDraft(slug) { try { return JSON.parse(lsGet("train.specDraft." + slug) || "null"); } catch (_) { return null; } }
function specCard() { return SPEC.slug ? (STATE.cards || []).filter(function (c) { return c.slug === SPEC.slug; })[0] : null; }
function specInput(card, text) {
  SPEC.slug = card.slug; SPEC.text = text; SPEC.dirty = text !== (card.spec || ""); SPEC.err = false;
  lsSet("train.specDraft." + card.slug, SPEC.dirty ? JSON.stringify({ text: text, at: Date.now() }) : null);
  SPEC.msg = SPEC.dirty ? "● Unsaved" : "";
  paintSave();
  clearTimeout(SPEC.timer);
  if (SPEC.dirty && autosaveOn()) SPEC.timer = setTimeout(saveSpec, 1500);
}
export function saveSpec() {
  clearTimeout(SPEC.timer);
  var card = specCard();
  if (!card || !SPEC.dirty || SPEC.busy) return Promise.resolve();
  var text = SPEC.text, slug = card.slug;
  SPEC.busy = true; SPEC.msg = "Saving…"; paintSave();
  return post("/api/train/card/" + slug + "/update", { spec: text })
    .then(function (d) {
      SPEC.busy = false;
      (STATE.cards || []).forEach(function (c) { if (c.slug === slug) c.spec = d.card.spec; });
      if (SPEC.slug === slug && SPEC.text === text) {            // typed more meanwhile = still dirty
        SPEC.dirty = false;
        lsSet("train.specDraft." + slug, null);
      }
      SPEC.msg = "✓ Saved " + new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      paintSave();
      if (SPEC.dirty && autosaveOn()) SPEC.timer = setTimeout(saveSpec, 1500);
    })
    .catch(function (e) {
      SPEC.busy = false; SPEC.err = true;
      SPEC.msg = "✖ Not saved — " + e.message + " (your text is kept)";
      paintSave();
    });
}
function paintSave() {
  var st = popEl.querySelector(".tdr-save"), btn = popEl.querySelector(".tdr-savebtn");
  if (st) {
    st.textContent = SPEC.msg;
    st.className = "tdr-save" + (SPEC.err ? " bad" : SPEC.dirty ? " warn" : " ok");
  }
  if (btn) {
    btn.hidden = autosaveOn() && !SPEC.err;
    btn.textContent = SPEC.err ? "Retry" : "Save";
    btn.disabled = !SPEC.dirty || SPEC.busy;
  }
}
window.addEventListener("beforeunload", function (e) {
  if (SPEC.dirty) { e.preventDefault(); e.returnValue = ""; }
});

// The format tools: they act on the editor's selection and write Markdown.
function edTool(ta, fn) {
  var a = ta.selectionStart, b = ta.selectionEnd, v = ta.value;
  var r = fn(v.slice(0, a), v.slice(a, b), v.slice(b));
  ta.value = r[0] + r[1] + r[2];
  ta.focus();
  ta.setSelectionRange(r[0].length + (r[3] || 0), r[0].length + r[1].length - (r[4] || 0));
  ta.dispatchEvent(new Event("input"));
}
function edWrap(ta, l, r, hint) {
  edTool(ta, function (pre, sel, post) { return [pre, l + (sel || hint) + r, post, l.length, r.length]; });
}
function edLines(ta, mk) {              // prefix each selected line; the same prefix again removes it
  edTool(ta, function (pre, sel, post) {
    var s = pre.lastIndexOf("\n") + 1, e = post.indexOf("\n");
    if (e < 0) e = post.length;
    var ls = (pre.slice(s) + sel + post.slice(0, e)).split("\n");
    var all = ls.every(function (x, i) { return x.indexOf(mk(i)) === 0; });
    var body = ls.map(function (x, i) {
      return all ? x.slice(mk(i).length) : mk(i) + x.replace(/^(#{1,6} |[-*] (\[[ x]\] )?|\d+\. |> )/, "");
    }).join("\n");
    return [pre.slice(0, s), body, post.slice(e)];
  });
}
// ↔ SOFT WRAP: a spec written with hard line breaks (a newline every ~90 chars) can't use a wide
// drawer in a plain textarea. So the editor SHOWS each hard-wrapped paragraph / list item as one
// line, and keeps, per shown line, the exact source text it came from: a line the operator does
// not touch is saved back byte-for-byte — the stored spec changes only where they type.
// Only what a Markdown reader already joins is joined — a paragraph's or list item's continuation,
// after a line long enough to be a wrap (a short line ended where its author meant it to); never
// headings, code blocks (indented fences too), tables, quotes, rules, list markers, blank lines.
var BLOCK_START = /^(#{1,6}\s|\s*```|\s*\||>|\s*([-*]|\d+\.)\s|\s*(---|\*\*\*)\s*$)/;
var WRAP_MIN = 60;
function softLines(src) {                 // → [{ v: the line shown, s: its source text }]
  var out = [], code = false, last = "";
  String(src || "").split("\n").forEach(function (line) {
    var fence = /^\s*```/.test(line), prev = out.length ? out[out.length - 1] : null;
    var joins = !code && !fence && line.trim() && !BLOCK_START.test(line) && prev && prev.v.trim()
      && last.replace(/\s+$/, "").length >= WRAP_MIN
      && !/^(#{1,6}\s|\s*```|>|\s*\||\s*(---|\*\*\*)\s*$)/.test(prev.v)
      // a list item takes only an INDENTED continuation; an unindented line starts a paragraph
      && (!/^\s*([-*]|\d+\.)\s/.test(prev.v) || /^\s{2,}\S/.test(line));
    if (fence) code = !code;
    if (joins) { prev.v = prev.v.replace(/\s+$/, "") + " " + line.trim(); prev.s += "\n" + line; }
    else out.push({ v: line, s: line });
    last = line;
  });
  return out;
}
// the editor's new text → its lines: the unchanged lines before and after the edit keep their source;
// a changed line is saved as typed — unless it is a joined line the editor showed (on opening, or
// from a paste) come back unchanged, e.g. by undo: then as its source
function softEdit(lines, text, known) {
  var nv = text.split("\n"), p = 0, q = 0;
  while (p < lines.length && p < nv.length && lines[p].v === nv[p]) p++;
  while (q < lines.length - p && q < nv.length - p && lines[lines.length - 1 - q].v === nv[nv.length - 1 - q]) q++;
  return lines.slice(0, p).concat(nv.slice(p, nv.length - q).map(function (v) {
    return { v: v, s: (known && known[v]) || v };
  }), lines.slice(lines.length - q));
}
function softShown(lines) { return lines.map(function (x) { return x.v; }).join("\n"); }
function softSource(lines) { return lines.map(function (x) { return x.s; }).join("\n"); }
var LINK = function (ta) { edTool(ta, function (pre, sel, post) { return [pre, "[" + (sel || "text") + "](https://)", post, 1, 0]; }); };
function formatTools(ta) {
  var bar = el("div", "tdr-tools");
  bar.setAttribute("role", "toolbar");
  bar.setAttribute("aria-label", "Format the spec");
  [["H1", "Heading 1", function () { edLines(ta, function () { return "# "; }); }],
   ["H2", "Heading 2", function () { edLines(ta, function () { return "## "; }); }],
   ["H3", "Heading 3", function () { edLines(ta, function () { return "### "; }); }], "|",
   ["B", "Bold (Ctrl+B)", function () { edWrap(ta, "**", "**", "bold text"); }],
   ["I", "Italic (Ctrl+I)", function () { edWrap(ta, "*", "*", "italic text"); }, "it"],
   ["</>", "Inline code", function () { edWrap(ta, "`", "`", "code"); }, "mo"], "|",
   ["• List", "Bullet list", function () { edLines(ta, function () { return "- "; }); }],
   ["1. List", "Numbered list", function () { edLines(ta, function (i) { return (i + 1) + ". "; }); }],
   ["☐ Task", "Task list", function () { edLines(ta, function () { return "- [ ] "; }); }], "|",
   ["{ }", "Code block", function () { edTool(ta, function (pre, sel, post) { return [pre, "\n```\n" + (sel || "code") + "\n```\n", post]; }); }, "mo"],
   ["❝", "Quote", function () { edLines(ta, function () { return "> "; }); }],
   ["🔗", "Link (Ctrl+K)", function () { LINK(ta); }],
   ["—", "Divider", function () { edTool(ta, function (pre, sel, post) { return [pre, sel + "\n\n---\n\n", post]; }); }]
  ].forEach(function (x) {
    if (x === "|") { bar.appendChild(el("span", "sep")); return; }
    var b = el("button", x[3] || null, x[0]);
    b.type = "button"; b.title = x[1]; b.setAttribute("aria-label", x[1]);
    b.addEventListener("mousedown", function (e) { e.preventDefault(); });   // keep the selection
    b.addEventListener("click", x[2]);
    bar.appendChild(b);
  });
  return bar;
}
export function designDrawer(card) {
  var head = el("div", "tdr-head");
  var row = el("div", "ty-pop-head");
  row.appendChild(el("span", "tc-chip st-designing", "designing"));
  row.appendChild(el("span", "tc-comp", compSummary(card.roles)));
  var x = el("button", "ty-pop-x", "×");
  x.type = "button"; x.title = "Close (Esc)"; x.setAttribute("aria-label", "close the card");
  x.addEventListener("click", function () { hidePop(true); });
  row.appendChild(fullBtn());
  row.appendChild(x);
  head.appendChild(row);
  var ti = el("input", "tdr-title-inp");
  ti.id = "tdr-title"; ti.value = card.title; ti.spellcheck = false;
  ti.setAttribute("aria-label", "Card title");
  ti.addEventListener("keydown", function (e) { if (e.key === "Enter") ti.blur(); });
  ti.addEventListener("blur", function () {
    var v = ti.value.trim();
    if (!v || v === card.title) { ti.value = card.title; return; }
    post("/api/train/card/" + card.slug + "/update", { title: v })
      .then(function (d) { card.title = d.card.title; refresh(); })
      .catch(function (e) { toast("Save failed: " + e.message); ti.value = card.title; });
  });
  head.appendChild(ti);
  var f = el("div", "tdr-fields");
  var sn = shortRow(card);
  if (sn) f.appendChild(sn);
  var rp = el("div", "tc-short");
  rp.appendChild(el("label", null, "📁 Where it builds (repo path)"));
  var rr = repoRow(card);
  rr.querySelector("input").placeholder = "~/my_project";
  rp.appendChild(rr);
  if (!card.repo_path) rp.appendChild(el("span", "tdr-need", "Needed before the card can be sealed."));
  f.appendChild(rp);
  head.appendChild(f);
  popEl.appendChild(head);

  var body = el("div", "tdr-body tdr-write");
  var mine = SPEC.slug === card.slug && SPEC.dirty;
  var text = mine ? SPEC.text : (card.spec || "");
  var draft = !mine && readDraft(card.slug);
  if (draft && draft.text !== (card.spec || "")) {
    var dv = el("div", "tdr-callout");
    dv.appendChild(el("b", null, "Unsaved draft from " + new Date(draft.at).toLocaleString([], { hour: "2-digit", minute: "2-digit", day: "numeric", month: "short" })));
    var acts = el("div", "ty-acts");
    var rs = el("button", null, "Restore it"), ds = el("button", null, "Discard");
    rs.type = ds.type = "button";
    rs.addEventListener("click", function () { pop.mode = "edit"; specInput(card, draft.text); renderDrawer(); });
    ds.addEventListener("click", function () { lsSet("train.specDraft." + card.slug, null); renderDrawer(); });
    acts.appendChild(rs); acts.appendChild(ds);
    dv.appendChild(acts);
    body.appendChild(dv);
  }
  var bar = el("div", "tdr-bar");
  bar.appendChild(el("span", "ty-pop-lbl", "spec"));
  var seg = el("div", "tdr-seg");
  [["read", "Formatted"], ["edit", "✎ Edit"]].forEach(function (m) {
    var b = el("button", null, m[1]);
    b.type = "button";
    b.setAttribute("aria-pressed", String(pop.mode === m[0]));
    b.addEventListener("click", function () { pop.mode = m[0]; renderDrawer(); });
    seg.appendChild(b);
  });
  bar.appendChild(seg);
  var r = el("div", "tdr-bar-r");
  var as = el("button", "tdr-switch");
  as.type = "button";
  as.setAttribute("aria-pressed", String(autosaveOn()));
  as.title = "Autosave: saves 1.5 s after you stop typing and when you leave the editor";
  as.appendChild(el("i"));
  as.appendChild(document.createTextNode("Autosave"));
  as.addEventListener("click", function () {
    lsSet("train.specAutosave", autosaveOn() ? "off" : null);
    as.setAttribute("aria-pressed", String(autosaveOn()));
    if (autosaveOn() && SPEC.dirty) saveSpec();
    paintSave();
  });
  r.appendChild(as);
  var sv = el("button", "tdr-savebtn", "Save");
  sv.type = "button";
  sv.addEventListener("click", function () { saveSpec(); });
  r.appendChild(sv);
  r.appendChild(el("span", "tdr-save"));
  bar.appendChild(r);
  body.appendChild(bar);
  if (pop.mode === "edit") {
    var ta = el("textarea", "tdr-editor");
    ta.id = "tdr-spec-" + card.slug;
    var lines = softLines(text);              // ↔ hard-wrapped lines shown joined: the text uses the width
    ta.value = softShown(lines); ta.spellcheck = false;
    ta.placeholder = "# What to build\n\n## Problem\n…\n\n## Behaviour\n1. …\n\n## Done means\n- …";
    // every joined line the editor has shown → its source, so undo / redo / re-paste map back exactly
    var known = Object.create(null);
    var learn = function (ls) { ls.forEach(function (x) { if (x.v !== x.s) known[x.v] = x.s; }); };
    learn(lines);
    ta.addEventListener("input", function () {
      lines = softEdit(lines, ta.value, known);
      specInput(card, softSource(lines));     // untouched lines are saved exactly as they were written
    });
    ta.addEventListener("paste", function (e) {  // a pasted hard-wrapped spec fills the width at once
      var pl = softLines(((e.clipboardData && e.clipboardData.getData("text/plain")) || "").replace(/\r\n?/g, "\n"));
      if (pl.every(function (x) { return x.v === x.s; })) return;       // nothing to join: a plain paste
      e.preventDefault();
      learn(pl);
      if (!document.execCommand("insertText", false, softShown(pl))) {    // execCommand keeps Ctrl+Z
        ta.setRangeText(softShown(pl), ta.selectionStart, ta.selectionEnd, "end");
        ta.dispatchEvent(new Event("input"));
      }
    });
    ta.addEventListener("blur", function () { if (autosaveOn()) saveSpec(); });
    ta.addEventListener("keydown", function (e) {
      if (!(e.ctrlKey || e.metaKey)) return;
      var k = e.key.toLowerCase();
      if (k === "s") { e.preventDefault(); saveSpec(); }
      else if (k === "b") { e.preventDefault(); edWrap(ta, "**", "**", "bold text"); }
      else if (k === "i") { e.preventDefault(); edWrap(ta, "*", "*", "italic text"); }
      else if (k === "k") { e.preventDefault(); LINK(ta); }
    });
    body.appendChild(formatTools(ta));
    body.appendChild(ta);
    body.appendChild(el("span", "ty-note", "Select text and press a tool, or type Markdown yourself. "
      + "Hard-wrapped lines are shown joined to fill the width; lines you don't edit save exactly as written."));
    setTimeout(function () { if (document.body.contains(ta)) ta.focus(); }, 0);
  } else if (text.trim()) {
    var md = mdRender(text);
    var v = el("div", "tdr-md");
    v.innerHTML = md.html;                              // mdRender escapes every text run
    v.title = "Double-click to edit";
    v.addEventListener("dblclick", function () { pop.mode = "edit"; renderDrawer(); });
    body.appendChild(v);
  } else {
    body.appendChild(el("div", "tdr-empty", "Nothing written yet — press ✎ Edit."));
  }
  popEl.appendChild(body);
  paintSave();
}

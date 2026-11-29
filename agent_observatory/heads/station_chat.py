"""Station chat view — the operator's "Quantum HUD" chat design (2026-10-23).

Source of the look: the operator's mockup at http://127.0.0.1:8140/
(/home/user/prototype_b1, Concept 1). Only its CHAT is taken over: operator
bubbles on the right, agent transmissions with an identity header, status pill
and Copy / Listen tools, and rendered markdown (bold, inline code, bullets with
◈ markers, code blocks).

The view is a transparent WebKit page fed from the lane's LaneTranscript model;
the model stays the only owner of the conversation. Rendering is a pure function
(`render_items`) so it is testable without a display. Navigation is blocked: a
link in a reply never turns the chat into a browser.
"""
from __future__ import annotations

import html
import json
import logging
import re
import time

from . import themes
from .transcript import ERROR, REPLY, SPOKEN, YOU

log = logging.getLogger("heads.station_chat")

# ----------------------------------------------------------------- markdown
_FENCE = re.compile(r"^```")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*)$")
_HEADING = re.compile(r"^\s*#{1,6}\s+(.*)$")


def _inline(text: str) -> str:
    """Escape, then a small safe inline subset: `code`, **bold**, [t](url)."""
    out, pos = [], 0
    for m in re.finditer(r"`([^`\n]+)`", text):
        out.append(_inline_plain(text[pos:m.start()]))
        out.append("<code>" + html.escape(m.group(1)) + "</code>")
        pos = m.end()
    out.append(_inline_plain(text[pos:]))
    return "".join(out)


def _inline_plain(text: str) -> str:
    t = html.escape(text)
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)",
               lambda m: f'<a title="{m.group(2)}">{m.group(1)}</a>', t)
    return t


def markdown_html(text: str) -> str:
    """Paragraphs, bullet/numbered lists, fenced code and headings."""
    blocks, para, items, code = [], [], [], None

    def flush():
        if para:
            blocks.append("<p>" + "<br>".join(_inline(p) for p in para) + "</p>")
            para.clear()
        if items:
            blocks.append("<ul>" + "".join(f"<li>{_inline(i)}</li>" for i in items)
                          + "</ul>")
            items.clear()

    for line in str(text or "").split("\n"):
        if code is not None:
            if _FENCE.match(line.strip()):
                blocks.append("<pre>" + html.escape("\n".join(code)) + "</pre>")
                code = None
            else:
                code.append(line)
            continue
        if _FENCE.match(line.strip()):
            flush()
            code = []
            continue
        if not line.strip():
            flush()
            continue
        m = _BULLET.match(line)
        if m:
            if para:
                flush()
            items.append(m.group(1))
            continue
        m = _HEADING.match(line)
        if m:
            flush()
            blocks.append("<p><strong>" + _inline(m.group(1)) + "</strong></p>")
            continue
        if items:
            flush()
        para.append(line.strip())
    if code is not None:
        blocks.append("<pre>" + html.escape("\n".join(code)) + "</pre>")
    flush()
    return "".join(blocks)


# ------------------------------------------------------------------- items
_STATUS = {"complete": ("● complete", "ok"), "partial": ("● streaming", "live"),
           "progress": ("● working", "live"), "working": ("● working", "live")}


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) if ts else ""


def render_items(entries, agent_name: str = "agent") -> list[dict]:
    """Transcript entries -> view items (pure; the page only lays them out)."""
    items = []
    for i, e in enumerate(entries):
        raw = (e.meta or {}).get("raw") or e.text
        if e.kind == YOU:
            items.append({"t": "you", "html": _inline(e.text), "at": _clock(e.at)})
        elif e.kind == REPLY:
            label, tone = _STATUS.get(e.state, ("● " + (e.state or "reply"), "live"))
            name = agent_name
            if e.source and e.source.lower() not in name.lower():
                name = f"{e.source} · {name}"
            items.append({"t": "reply", "i": i, "name": name, "status": label,
                          "tone": tone, "html": markdown_html(raw),
                          "at": _clock(e.updated_at or e.at),
                          "spoken": bool(e.spoken)})
        elif e.kind == SPOKEN:
            items.append({"t": "note", "tone": "spoken", "html": "🔊 " + _inline(e.text)})
        elif e.kind == ERROR:
            items.append({"t": "note", "tone": "error", "html": "⚠ " + _inline(e.text)})
        else:                                   # SYSTEM / station lines
            text = re.sub(r"^\[(station|you said|error)\]\s*", "", e.text)
            items.append({"t": "note", "tone": "system", "html": _inline(text)})
    return items


# -------------------------------------------------------------------- page
PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<style>
:root { --font-sans: "Inter","Segoe UI","Ubuntu","Noto Sans",sans-serif;
        --font-mono: "JetBrains Mono","Ubuntu Mono","DejaVu Sans Mono",monospace;
        --acc: #00f0ff; --acc2: #5aa6ff; --acc-dim: rgba(0,240,255,.18);
        --card: rgba(12,19,32,.78); --line: rgba(90,180,255,.28); --radius: 14px; }
body.lane-local { --acc: #ffb84d; --acc2: #ff8c00; --acc-dim: rgba(255,184,77,.16);
                  --card: rgba(26,20,14,.78); --line: rgba(255,184,77,.28); }
html, body { margin: 0; height: 100%; background: transparent; color: #f2f5fa;
             font-family: var(--font-sans); overflow: hidden; }
/* the GTK card around this page draws the border and the composer dock; the
   glass is drawn here (a transparent WebKit view shows the window background) */
.card { position: absolute; inset: 0; background: var(--card);
        border-radius: var(--radius) var(--radius) 0 0; overflow: hidden; display: flex;
        flex-direction: column; }
.card::before { content: ""; position: absolute; top: 0; left: 0; right: 0; height: 2px;
        background: linear-gradient(90deg, transparent, var(--acc) 30%, var(--acc2) 70%, transparent);
        opacity: .8; }
.card::after { content: ""; position: absolute; bottom: 0; right: 0; width: 14px; height: 14px;
        border-right: 2px solid var(--acc); border-bottom: 2px solid var(--acc); opacity: .5;
        pointer-events: none; }
.stream { flex: 1; padding: 16px 20px; display: flex; flex-direction: column; gap: 16px;
          overflow-y: auto; }
.stream::-webkit-scrollbar { width: 6px; }
.stream::-webkit-scrollbar-track { background: rgba(0,0,0,.2); }
.stream::-webkit-scrollbar-thumb { background: var(--line); border-radius: 3px; }
.empty { margin: auto; color: #8d97aa; font-size: 13px; text-align: center; }
.you { align-self: flex-end; max-width: 90%; display: flex; flex-direction: column;
       align-items: flex-end; gap: 5px; }
.meta { display: flex; gap: 8px; font-family: var(--font-mono); font-size: 11px; color: #aab4c6;
        text-transform: uppercase; letter-spacing: .5px; }
.meta .op { color: var(--acc); font-weight: 700; }
.bubble-you { background: linear-gradient(135deg, rgba(24,34,54,.9), rgba(16,24,40,.85));
        border: 1px solid var(--line); border-left: 3px solid var(--acc);
        --r: min(10px, var(--radius)); border-radius: var(--r) var(--r) 2px var(--r);
        padding: 10px 16px; font-size: 14px; line-height: 1.5;
        box-shadow: 0 4px 16px rgba(0,0,0,.35); white-space: pre-wrap; }
.reply { align-self: flex-start; width: 100%; display: flex; flex-direction: column; gap: 8px; }
.rhead { display: flex; align-items: center; justify-content: space-between; gap: 8px;
         padding-bottom: 6px; border-bottom: 1px solid rgba(255,255,255,.08);
         font-family: var(--font-mono); font-size: 11.5px; flex-wrap: wrap; }
.ident { display: flex; align-items: center; gap: 8px; min-width: 0; }
.name { font-weight: 700; color: var(--acc); letter-spacing: .5px; overflow: hidden;
        text-overflow: ellipsis; white-space: nowrap; }
.status { font-size: 10.5px; padding: 2px 7px; border-radius: 999px; white-space: nowrap; }
.status.ok { color: #38d99a; background: rgba(56,217,154,.12); border: 1px solid rgba(56,217,154,.3); }
.status.live { color: #ffb84d; background: rgba(255,184,77,.12); border: 1px solid rgba(255,184,77,.3); }
.tools { display: flex; align-items: center; gap: 8px; }
.tele { color: #aab4c6; font-size: 10.5px; }
.tools button { background: rgba(255,255,255,.06); border: 1px solid rgba(255,255,255,.14);
        color: #ccd5e3; padding: 3px 8px; border-radius: 6px; font: 600 11px var(--font-sans);
        cursor: pointer; }
.tools button:hover { background: var(--acc-dim); border-color: var(--acc); color: #fff; }
.bubble { background: rgba(14,20,32,.6); border: 1px solid rgba(255,255,255,.08);
          border-radius: min(10px, var(--radius)); padding: 14px 18px; font-size: 14.5px;
          line-height: 1.6;
          box-shadow: inset 0 1px 0 rgba(255,255,255,.04); overflow-wrap: anywhere; }
.bubble p { margin: 0 0 12px; } .bubble p:last-child { margin-bottom: 0; }
.bubble strong { color: #fff; font-weight: 700; text-shadow: 0 0 8px rgba(255,255,255,.2); }
.bubble code { font-family: var(--font-mono); font-size: 12.5px; background: var(--acc-dim);
        color: var(--acc); border: 1px solid var(--line); padding: 1px 6px; border-radius: 5px; }
.bubble pre { margin: 10px 0; padding: 12px 14px; background: rgba(6,10,18,.85);
        border: 1px solid var(--line); border-radius: 8px; font-family: var(--font-mono);
        font-size: 13px; color: #ccd5e3; overflow-x: auto; white-space: pre; }
.bubble ul { margin: 8px 0 12px; padding-left: 20px; list-style: none; }
.bubble li { position: relative; margin-bottom: 6px; padding-left: 6px; }
.bubble li::before { content: "◈"; position: absolute; left: -16px; color: var(--acc);
        font-size: 11px; top: 2px; }
.bubble a { color: var(--acc2); border-bottom: 1px dashed var(--acc2); }
.note { align-self: center; max-width: 92%; font-family: var(--font-mono); font-size: 11.5px;
        color: #8d97aa; text-align: center; }
.note.error { color: #ff8a8a; } .note.spoken { color: #aab4c6; }
/* chat templates (heads/themes.py): each block names BOTH lanes, so the local
   LLM's amber default above never survives a chosen template */
body.theme-bridge, body.lane-local.theme-bridge {
  --acc:#38bdf8; --acc2:#7dd3fc; --acc-dim:rgba(56,189,248,.14);
  --card:rgba(13,18,28,.78); --line:rgba(56,189,248,.34);
}
body.theme-solar, body.lane-local.theme-solar {
  --acc:#f59e0b; --acc2:#fde68a; --acc-dim:rgba(245,158,11,.16);
  --card:rgba(21,15,8,.80); --line:rgba(251,191,36,.42);
}
body.theme-glacier, body.lane-local.theme-glacier {
  --acc:#38bdf8; --acc2:#e0f2fe; --acc-dim:rgba(56,189,248,.18);
  --card:rgba(8,20,36,.74); --line:rgba(125,211,252,.44); --radius:14px;
}
body.theme-orchid, body.lane-local.theme-orchid {
  --acc:#c084fc; --acc2:#f5d0fe; --acc-dim:rgba(192,132,252,.18);
  --card:rgba(21,10,32,.78); --line:rgba(216,180,254,.42); --radius:14px;
}
body.theme-citadel, body.lane-local.theme-citadel {
  --acc:#7aa2f7; --acc2:#bb9af7; --acc-dim:rgba(122,162,247,.16);
  --bg:#090b13; --card:rgba(9,11,19,.92); --line:rgba(122,162,247,.44); --radius:5px;
  --font-sans:var(--font-mono);
  font-family:"JetBrains Mono","Fira Code",ui-monospace,monospace;
}
body.theme-citadel .bubble-you, body.theme-citadel .bubble { font-size: 13px; }
body.theme-sanctum, body.lane-local.theme-sanctum {
  --acc:#10b981; --acc2:#a7f3d0; --acc-dim:rgba(16,185,129,.16);
  --card:rgba(8,19,16,.78); --line:rgba(52,211,153,.40); --radius:16px;
}
</style></head><body class="__LANE__"><div class="card"><div class="stream" id="s">
<div class="empty" id="empty">__EMPTY__</div></div></div>
<script>
const S = document.getElementById("s");
function post(m) { try { window.webkit.messageHandlers.hc.postMessage(JSON.stringify(m)); } catch (e) {} }
function esc(t) { const d = document.createElement("div"); d.textContent = t; return d.innerHTML; }
window.hcRender = function (items, empty) {
  const atEnd = S.scrollHeight - S.scrollTop - S.clientHeight < 40;
  let h = "";
  for (const it of items) {
    if (it.t === "you") {
      h += '<div class="you"><div class="meta"><span class="op">👤 OPERATOR</span><span>' +
           esc(it.at) + '</span></div><div class="bubble-you">' + it.html + '</div></div>';
    } else if (it.t === "reply") {
      h += '<div class="reply"><div class="rhead"><div class="ident"><span class="name">' +
           esc(it.name) + '</span><span class="status ' + it.tone + '">' + esc(it.status) +
           '</span></div><div class="tools"><span class="tele">' + esc(it.at) +
           (it.spoken ? ' · 🔊 spoken' : '') + '</span>' +
           '<button data-copy="' + it.i + '">📋 Copy</button>' +
           '<button data-listen="' + it.i + '">🔊 Listen</button></div></div>' +
           '<div class="bubble">' + it.html + '</div></div>';
    } else {
      h += '<div class="note ' + it.tone + '">' + it.html + '</div>';
    }
  }
  S.innerHTML = h || ('<div class="empty">' + esc(empty || "") + '</div>');
  if (atEnd) S.scrollTop = S.scrollHeight;
};
document.addEventListener("click", (ev) => {
  const b = ev.target.closest("button");
  if (b && b.dataset.copy !== undefined) post({copy: +b.dataset.copy});
  if (b && b.dataset.listen !== undefined) post({listen: +b.dataset.listen});
  if (ev.target.closest("a")) ev.preventDefault();
});
post({ready: true});
</script></body></html>"""


def page_html(lane_id: str, empty: str, theme: str = themes.DEFAULT_THEME) -> str:
    lane = "lane-local" if lane_id == "local_llm" else "lane-agent"
    return (PAGE.replace("__LANE__", f"{lane} {themes.chat_body_class(theme)}")
            .replace("__EMPTY__", html.escape(empty)))


class ChatView:
    """Transparent WebKit chat page for one lane. `widget` goes in the layout;
    `show(entries, name)` re-renders (idempotent). `on_copy(entry_index)` and
    `on_listen(entry_index)` are called for the per-reply tools."""

    def __init__(self, lane_id: str, empty: str, on_copy=None, on_listen=None,
                 theme: str = themes.DEFAULT_THEME):
        import gi
        gi.require_version("Gdk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import Gdk, WebKit2
        self.lane_id = lane_id
        self.empty = empty
        self.on_copy, self.on_listen = on_copy, on_listen
        self._ready = False
        self._pending = None
        ucm = WebKit2.UserContentManager()
        ucm.connect("script-message-received::hc", self._on_message)
        ucm.register_script_message_handler("hc")
        view = WebKit2.WebView.new_with_user_content_manager(ucm)
        try:
            view.set_background_color(Gdk.RGBA(0, 0, 0, 0))
        except Exception:
            pass
        st = view.get_settings()
        for prop, val in (("enable-developer-extras", False), ("enable-javascript", True)):
            try:
                st.set_property(prop, val)
            except Exception:
                pass
        view.connect("decide-policy", self._on_policy)
        view.connect("context-menu", lambda *a: True)     # no "Reload"/"Back" menu
        view.set_hexpand(True)
        view.set_vexpand(True)
        self.theme = theme
        view.load_html(page_html(lane_id, empty, theme), "about:blank")
        self.widget = view

    def _on_policy(self, _view, decision, kind):
        from gi.repository import WebKit2
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            if uri != "about:blank":
                decision.ignore()
                return True
        elif kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            decision.ignore()
            return True
        return False

    def _on_message(self, _ucm, result):
        try:
            v = result.get_js_value()
            msg = json.loads(v.to_string())
        except Exception:
            return
        if msg.get("ready"):
            self._ready = True
            if self._pending is not None:
                self._push(self._pending)
        elif "copy" in msg and self.on_copy:
            self.on_copy(int(msg["copy"]))
        elif "listen" in msg and self.on_listen:
            self.on_listen(int(msg["listen"]))

    def set_theme(self, theme: str):
        """Switch the page's theme class in place (no reload, scroll kept)."""
        self.theme = theme
        cls = themes.chat_body_class(theme)
        js = ("document.body.className = document.body.className.split(' ')"
              ".filter(c => !c.startsWith('theme-')).concat([%s]).join(' ');"
              % json.dumps(cls))
        try:
            self.widget.evaluate_javascript(js, -1, None, None, None, None, None)
        except Exception:
            try:
                self.widget.run_javascript(js, None, None)
            except Exception:
                log.debug("chat theme switch failed", exc_info=True)

    def show(self, items: list[dict]):
        self._pending = items
        if self._ready:
            self._push(items)

    def _push(self, items):
        js = f"window.hcRender({json.dumps(items)}, {json.dumps(self.empty)});"
        try:
            self.widget.evaluate_javascript(js, -1, None, None, None, None, None)
        except Exception:
            try:
                self.widget.run_javascript(js, None, None)
            except Exception:
                log.debug("chat render failed", exc_info=True)

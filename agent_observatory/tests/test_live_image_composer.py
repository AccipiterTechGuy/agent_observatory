"""Screenshot composer: paste / drop / picker chips and the guarded Send (run 2026-10-25_0002).

The behaviour lives in ``static/attach_composer.js`` (the browser half of the attachment_store
unit; ``app.js`` only mounts it). The SHIPPED file is executed in node over stubbed DOM, fetch and
XMLHttpRequest — the ``test_item3_ui_half.py`` approach: nothing in it is rewritten to make it
run, and its collaborators (the pane selection, the composer elements, the page's send and status
line) arrive through ``AttachComposer.mount(opts)`` exactly as ``app.js`` passes them.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

_STATIC = Path(__file__).resolve().parent.parent / "static"
_MODULE_JS = (_STATIC / "attach_composer.js").read_text(encoding="utf-8")
_APP_JS = (_STATIC / "app.js").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


_HARNESS = textwrap.dedent(r"""
    const [src, scenario] = process.argv.slice(1);
    function makeEl(id) {
      const e = { id, value: "", hidden: false, disabled: false, title: "", textContent: "",
        className: "", children: [], style: {}, handlers: {}, selectionStart: null,
        selectionEnd: null, files: [], src: "", alt: "",
        classList: { s: new Set(), add(c) { this.s.add(c); }, remove(c) { this.s.delete(c); },
                     contains(c) { return this.s.has(c); } },
        appendChild(c) { this.children.push(c); return c; },
        addEventListener(t, fn) { this.handlers[t] = fn; },
        setAttribute() {}, contains() { return false; }, click() { (this.handlers.click || (() => {}))(); },
      };
      Object.defineProperty(e, "textContent", {
        get() { return this._t || ""; }, set(v) { this._t = v; if (v === "") this.children = []; } });
      return e;
    }
    const els = {};
    ["composer-input", "composer-send", "attach-rail", "composer-file", "composer-attach",
     "composer"].forEach((id) => { els[id] = makeEl(id); });
    const document = { getElementById: (id) => els[id] || null, createElement: () => makeEl("") };
    const el = (tag, cls, text) => { const e = makeEl(""); e.className = cls || "";
                                     if (text != null) e.textContent = text; return e; };
    const statuses = [];
    const setCStatus = (m, c) => statuses.push([m, c || ""]);
    const xhrs = [];
    class XMLHttpRequest {
      constructor() { this.upload = {}; xhrs.push(this); }
      open(m, u) { this.method = m; this.url = u; }
      send(body) { this.body = body; }
      abort() { this.aborted = true; if (this.onabort) this.onabort(); }
      finish(status, obj) { this.status = status; this.responseText = JSON.stringify(obj); this.onload(); }
    }
    class FormData { constructor() { this.parts = []; } append(k, v, n) { this.parts.push([k, n]); } }
    const URL = { createObjectURL: () => "blob:local", revokeObjectURL: () => {} };
    const fetches = [];
    let support = { ok: true, enabled: true, cli: "claude",
                    limits: { max_per_turn: 4, max_bytes: 5 * 1048576 } };
    const fetch = async (url, opts) => { fetches.push([(opts && opts.method) || "GET", url]);
      return { ok: true, json: async () => support }; };
    const sends = [];
    let sendResult = { ok: true, d: { ok: true } };
    let releaseSend = null;
    const hintsSeen = [];
    const sendToPane = (body, hints) => { sends.push(body); hintsSeen.push(hints);
      return new Promise((res) => { releaseSend = () => res(sendResult); }); };
    const window = {};
    new Function("window", "document", "XMLHttpRequest", "FormData", "URL", "fetch", src)(
      window, document, XMLHttpRequest, FormData, URL, fetch);
    let selPaneId = "A";
    const api = window.AttachComposer.mount({
      input: els["composer-input"], paneId: () => selPaneId, send: sendToPane,
      setStatus: setCStatus, rail: els["attach-rail"], sendBtn: els["composer-send"],
      attachBtn: els["composer-attach"], fileInput: els["composer-file"],
      dropTarget: els["composer"], surface: "live" });
    api.setSel = (v) => { selPaneId = v; };
    api.shown = () => api.shownPane();
    const tick = () => new Promise((r) => setTimeout(r, 0));
    const file = (name, type) => ({ name, type: type || "image/png", size: 1000 });
    const input = els["composer-input"], send = els["composer-send"], rail = els["attach-rail"];
    const out = {};
    (async () => {
      api.syncDraft();
      const S = {
        async paste() {
          let prevented = false;
          input.value = "say ";
          input.selectionStart = input.selectionEnd = 4;
          const ev = (items, text) => ({ clipboardData: { items, getData: () => text },
                                         preventDefault: () => { prevented = true; } });
          input.handlers.paste(ev([{ kind: "string", type: "text/plain" }], "plain words"));
          out.text_prevented = prevented;
          out.text_chips = api.draftFor("A").chips.length;
          prevented = false;
          input.handlers.paste(ev([{ kind: "file", type: "image/png",
                                    getAsFile: () => file("image.png") }], "hello"));
          await tick(); await tick();
          out.image_prevented = prevented;
          out.value_after = input.value;
          out.chips = api.draftFor("A").chips.map((c) => c.status);
          out.upload_url = xhrs[0] && xhrs[0].url;
          out.send_disabled_while_uploading = send.disabled;
          input.handlers.keydown({ key: "Enter", preventDefault() {} });
          await tick();
          out.sends_while_uploading = sends.length;
          xhrs[0].finish(200, { ok: true, attachments: [{ id: "id1", thumbnail_url: "/t/id1",
                                                          width: 5, height: 4, bytes: 9 }] });
          out.after_upload = api.draftFor("A").chips.map((c) => [c.status, c.id]);
          out.send_disabled_after_upload = send.disabled;
          out.rail_hidden = rail.hidden;
          // one Enter + a second Enter + a click while in flight = ONE send
          input.handlers.keydown({ key: "Enter", preventDefault() {} });
          input.handlers.keydown({ key: "Enter", preventDefault() {} });
          send.handlers.click();
          await tick();
          out.sends = sends.map((b) => b);
          out.hints = hintsSeen;
          out.send_disabled_in_flight = send.disabled;
          out.value_in_flight = input.value;
          releaseSend(); await tick(); await tick();
          out.value_after_ok = input.value;
          out.chips_after_ok = api.draftFor("A").chips.length;
        },
        async refused() {
          input.value = "look";
          api.addImages([file("a.png")], "picker");
          await tick(); await tick();
          xhrs[0].finish(200, { ok: true, attachments: [{ id: "id9" }] });
          sendResult = { ok: false, d: { ok: false, error: "the terminal already has an unsent draft" } };
          input.handlers.keydown({ key: "Enter", preventDefault() {} });
          await tick(); releaseSend(); await tick(); await tick();
          out.value = input.value;
          out.chips = api.draftFor("A").chips.map((c) => [c.status, c.id]);
          out.send_disabled = send.disabled;
        },
        async multiline() {
          let prevented = false;
          const key = (o) => input.handlers.keydown(Object.assign(
            { key: "Enter", preventDefault() { prevented = true; } }, o));
          input.value = "line one";
          key({ shiftKey: true });                 // Shift+Enter: the textarea's own new line
          out.shift_prevented = prevented; out.shift_sends = sends.length;
          key({ isComposing: true });              // an IME confirming its composition
          out.ime_sends = sends.length;
          input.value = "line one\n  +-- line two\tcell";
          prevented = false;
          key({});
          await tick();
          out.enter_prevented = prevented;
          out.sends = sends.map((b) => b);
          out.has_input_handler = typeof input.handlers.input === "function";
        },
        async switch_panes() {
          input.value = "draft A";
          api.addImages([file("a.png")], "drop");
          await tick(); await tick();
          api.setSel("B"); api.syncDraft();
          out.shown = api.shown();
          out.value_B = input.value;
          xhrs[0].finish(200, { ok: true, attachments: [{ id: "idA" }] });   // late upload
          out.rail_hidden_on_B = rail.hidden;
          out.B_chips = api.draftFor("B").chips.length;
          out.A_chips = api.draftFor("A").chips.map((c) => [c.status, c.id]);
          api.setSel("A"); api.syncDraft();
          out.value_back = input.value;
          out.rail_hidden_on_A = rail.hidden;
        },
        async unsupported() {
          support = { ok: true, enabled: false, cli: "kimi", reason: "image paste not supported for kimi yet" };
          api.addImages([file("a.png")], "paste");
          await tick(); await tick();
          out.chips = api.draftFor("A").chips.map((c) => [c.status, c.error]);
          out.uploads = xhrs.length;
          input.value = "x";
          input.handlers.keydown({ key: "Enter", preventDefault() {} });
          await tick();
          out.sends = sends.length;
          out.last_status = statuses[statuses.length - 1];
          api.removeChip("A", api.draftFor("A").chips[0]);
          out.after_remove = api.draftFor("A").chips.length;
        },
        async filters() {
          api.addImages([file("x.gif", "image/gif"), file("y.svg", "image/svg+xml")], "drop");
          await tick();
          out.chips = api.draftFor("A").chips.length;
          out.status = statuses[statuses.length - 1];
          let prevented = false;
          els["composer"].handlers.dragover({ dataTransfer: { types: ["text/plain"] },
                                              preventDefault: () => { prevented = true; } });
          out.text_drag_prevented = prevented;
          const dt = { types: ["Files"], files: [file("s.png")], dropEffect: "" };
          els["composer"].handlers.dragover({ dataTransfer: dt, preventDefault: () => { prevented = true; } });
          out.file_drag_prevented = prevented;
          out.highlight = els["composer"].classList.contains("drop-on");
          els["composer"].handlers.drop({ dataTransfer: dt, preventDefault() {} });
          await tick(); await tick();
          out.after_drop = api.draftFor("A").chips.length;
          out.highlight_after = els["composer"].classList.contains("drop-on");
          for (let i = 0; i < 5; i++) api.addImages([file(i + ".png")], "picker");
          await tick(); await tick(); await tick();
          out.over_cap = api.draftFor("A").chips.map((c) => c.status);
        },
        async ceiling() {
          support = { ok: true, enabled: true, cli: "codex",
                      limits: { max_per_turn: 20, max_bytes: 5 * 1048576 } };
          const files = [];
          for (let i = 0; i < 21; i++) files.push(file(i + ".png"));
          api.addImages(files, "drop");
          await tick(); await tick();
          const chips = api.draftFor("A").chips;
          out.statuses = chips.map((c) => c.status);
          out.error = chips[20].error;
          out.status_line = statuses[statuses.length - 1];
          input.value = "twenty-one";
          input.handlers.keydown({ key: "Enter", preventDefault() {} });
          await tick();
          out.sends = sends.length;
          out.text_kept = input.value;
          out.xhrs = xhrs.length;
          api.removeChip("A", chips[20]);
          out.after_remove = api.draftFor("A").chips.map((c) => c.status);
        },
        async per_cli_limit() {
          support = { ok: true, enabled: true, cli: "hermes", max_images: 2,
                      limits: { max_per_turn: 20, max_bytes: 5 * 1048576 } };
          api.addImages([file("a.png"), file("b.png"), file("c.png")], "picker");
          await tick(); await tick();
          const chips = api.draftFor("A").chips;
          out.statuses = chips.map((c) => c.status);
          out.error = chips[2].error;
        },
        async too_big() {
          const big = { name: "big.png", type: "image/png", size: 6 * 1048576 };
          api.addImages([big], "paste");
          await tick(); await tick();
          out.chips = api.draftFor("A").chips.map((c) => [c.status, c.error]);
          out.xhrs = xhrs.length;
        },
      };
      await S[scenario]();
      console.log(JSON.stringify(out));
    })().catch((e) => { console.error((e && e.stack) || String(e)); process.exit(1); });
""")


def run(scenario: str) -> dict:
    node = subprocess.run(["node", "-e", _HARNESS, "--", _MODULE_JS, scenario],
                          capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert node.returncode == 0, node.stderr
    return json.loads(node.stdout)


def test_the_module_is_the_one_home_of_the_attachment_behaviour():
    assert "function sendComposer()" in _MODULE_JS and "function addImages(" in _MODULE_JS
    assert '"paste"' in _MODULE_JS and '"drop"' in _MODULE_JS
    assert "window.AttachComposer = " in _MODULE_JS


def test_app_js_only_mounts_it_and_keeps_no_attachment_logic():
    import re
    assert "window.AttachComposer.mount(" in _APP_JS
    for needle in ("/attachments", "image_support", "attachment_ids", "FormData", "XMLHttpRequest",
                   "clipboardData", "image/png", "att-chip", "MAX_CHIPS",
                   "supportCache", "uploadChip", "addImages", "removeChip", "IMAGE_TYPES"):
        assert needle not in _APP_JS, f"app.js still carries attachment logic: {needle}"
    assert not re.search(r"\bdrafts\b", _APP_JS)


def test_live_html_loads_the_module_before_app_js_with_the_cache_buster():
    html = (_STATIC.parent / "templates" / "live.html").read_text(encoding="utf-8")
    mod = '<script src="/static/attach_composer.js?v={{ asset_v }}"></script>'
    app = '<script src="/static/app.js?v={{ asset_v }}"></script>'
    assert mod in html and app in html and html.index(mod) < html.index(app)


def test_plain_paste_is_native_and_an_image_paste_uploads_then_sends_once():
    r = run("paste")
    assert r["text_prevented"] is False and r["text_chips"] == 0, "plain text paste untouched"
    assert r["image_prevented"] is True
    assert r["value_after"] == "say hello", "the paste's text part is inserted exactly once"
    assert r["chips"] == ["uploading"]
    assert r["upload_url"] == "/api/pane/A/attachments?surface=live&gesture=paste"
    assert r["send_disabled_while_uploading"] is True and r["sends_while_uploading"] == 0
    assert r["after_upload"] == [["ready", "id1"]] and r["send_disabled_after_upload"] is False
    assert r["rail_hidden"] is False
    assert r["sends"] == [{"text": "say hello", "enter": True, "attachment_ids": ["id1"]}]
    assert r["hints"] == [{"busy": "sending 1 image…", "done": "sent ✓ — 1 image", "interact": True}]
    assert r["send_disabled_in_flight"] is True
    assert r["value_in_flight"] == "say hello", "nothing clears before the response"
    assert r["value_after_ok"] == "" and r["chips_after_ok"] == 0


def test_a_refused_send_keeps_the_text_and_the_chip():
    r = run("refused")
    assert r["value"] == "look" and r["chips"] == [["ready", "id9"]] and r["send_disabled"] is False


def test_a_draft_belongs_to_its_pane_and_a_late_upload_never_moves():
    r = run("switch_panes")
    assert r["shown"] == "B" and r["value_B"] == ""
    assert r["rail_hidden_on_B"] is True and r["B_chips"] == 0
    assert r["A_chips"] == [["ready", "idA"]]
    assert r["value_back"] == "draft A" and r["rail_hidden_on_A"] is False


def test_an_unsupported_cli_shows_its_reason_and_nothing_uploads_or_sends():
    r = run("unsupported")
    assert r["chips"] == [["error", "image paste not supported for kimi yet"]]
    assert r["uploads"] == 0 and r["sends"] == 0
    assert "remove the image" in r["last_status"][0]
    assert r["after_remove"] == 0


def test_only_images_are_taken_and_text_drags_stay_native():
    r = run("filters")
    assert r["chips"] == 0 and "only PNG, JPEG or WebP" in r["status"][0]
    assert r["text_drag_prevented"] is False
    assert r["file_drag_prevented"] is True and r["highlight"] is True
    assert r["after_drop"] == 1 and r["highlight_after"] is False
    assert r["over_cap"].count("error") == 2 and r["over_cap"].count("uploading") == 4


def test_the_ceiling_is_the_servers_one_number_and_a_21st_image_is_refused_readably():
    r = run("ceiling")
    assert r["statuses"] == ["uploading"] * 20 + ["error"]
    assert r["error"].startswith("at most 20 images per message")
    assert r["status_line"][0].endswith(r["error"]) and r["status_line"][1] == "bad"
    assert r["xhrs"] == 20, "the refused image never uploads"
    assert r["sends"] == 0 and r["text_kept"] == "twenty-one", "the draft is kept"
    assert r["after_remove"] == ["uploading"] * 20


def test_a_cli_with_a_recorded_failing_test_keeps_its_own_smaller_limit():
    r = run("per_cli_limit")
    assert r["statuses"] == ["uploading", "uploading", "error"]
    assert r["error"].startswith("hermes reads at most 2 images per message")


def test_the_size_limit_comes_from_the_server_too():
    r = run("too_big")
    assert r["chips"] == [["error", "larger than 5.0 MB"]] and r["xhrs"] == 0


def test_the_composer_keeps_line_breaks_enter_sends_and_shift_enter_is_a_new_line():
    """A one-line <input> dropped the line breaks of a pasted plan, and the agent got it as one
    long line of keystrokes instead of a paste. The composer is a textarea now: Shift+Enter (and an
    IME's Enter) stay in the box, Enter sends, and the text goes out with its line breaks."""
    html = (_STATIC.parent / "templates" / "live.html").read_text(encoding="utf-8")
    assert '<textarea id="composer-input"' in html
    assert '<input type="text" id="composer-input"' not in html
    out = run("multiline")
    assert out["shift_prevented"] is False and out["shift_sends"] == 0
    assert out["ime_sends"] == 0
    assert out["enter_prevented"] is True
    assert out["sends"] == [{"text": "line one\n  +-- line two\tcell", "enter": True}]
    assert out["has_input_handler"] is True

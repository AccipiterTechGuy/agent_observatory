/* attach_composer.js — screenshots in chat, the browser half of the unit (attachment_store).
 *
 * EVERY chip, paste, drop, picker, upload and send-gate behaviour lives here, behind one global:
 *
 *   const ac = window.AttachComposer.mount({
 *     input,                 // the composer's text box (<input>/<textarea>)            required
 *     paneId: () => id,      // the pane the composer is showing right now (or null)    required
 *     send: (body, hints) => Promise<{ok, d}>,  // the page's own send; body = {text, enter, attachment_ids?}
 *     setStatus: (msg, cls) => {},        // the page's status line ("bad" | "busy" | "")
 *     rail, sendBtn, attachBtn, fileInput, dropTarget,   // optional elements
 *     surface: "live",       // what the server logs as the upload's surface
 *   });
 *   ac.syncDraft();          // call whenever the selected pane changes
 *
 * Any future composer mounts this same module; app.js keeps no attachment logic of its own.
 *
 * What it does (train run 2026-10-25_0002, moved here unchanged by the 2026-10-27 card):
 *   * Ctrl+V / drop a screenshot onto the composer, or pick a file with the attach button: a chip
 *     appears and the image uploads to the pane's private store (POST /api/pane/{id}/attachments —
 *     never a terminal write). On Send the server types the stored path(s) with the caption, in
 *     the selected CLI's qualified form. The client never sends a path.
 *   * a DRAFT (text + chips) belongs to the pane it was started in: switching panes parks it,
 *     and an upload that finishes late lands in ITS pane's draft, never the shown one;
 *   * Send is disabled while an upload is pending or a send is in flight; one click or Enter
 *     sends once, and text + chips clear only after a successful response — a refusal keeps
 *     everything and shows why.
 *   * the per-message ceiling is the SERVER'S (`limits.max_per_turn` of /image_support — one
 *     number for every agent). A CLI that has a recorded failing test also reports its own
 *     `max_images`; no other per-agent count exists. An image over the ceiling becomes a red chip
 *     with the reason and the draft is kept.
 */
(function () {
  "use strict";

  const IMAGE_TYPES = ["image/png", "image/jpeg", "image/webp"];
  const SUPPORT_TTL_MS = 30000;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function fmtBytes(n) {
    return n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB";
  }

  function insertAtCursor(input, text) {
    const a = input.selectionStart == null ? input.value.length : input.selectionStart;
    const b = input.selectionEnd == null ? a : input.selectionEnd;
    input.value = input.value.slice(0, a) + text + input.value.slice(b);
    input.selectionStart = input.selectionEnd = a + text.length;
  }

  // The composer is a textarea that sits as one line: grow it to its content (CSS caps the
  // height and scrolls past that). A stub element without layout (tests) is left alone.
  function fitHeight(input) {
    if (!input || !input.style || typeof input.scrollHeight !== "number") return;
    input.style.height = "auto";
    input.style.height = input.scrollHeight + "px";
  }

  function mount(opts) {
    const cInput = opts.input;
    const cSend = opts.sendBtn || null;
    const cRail = opts.rail || null;
    const cFile = opts.fileInput || null;
    const cAttach = opts.attachBtn || null;
    const composer = opts.dropTarget || null;
    const surface = opts.surface || "live";
    const paneId = typeof opts.paneId === "function" ? opts.paneId : () => null;
    const setCStatus = opts.setStatus || function () {};
    const sendToPane = opts.send;

    const drafts = new Map();     // pane_id -> {text, chips:[…], sending}
    const supportCache = new Map();   // pane_id -> {at, sup}
    let draftPane = null;         // the pane whose draft the composer is showing
    let chipSeq = 0;

    function draftFor(pid) {
      let d = drafts.get(pid);
      if (!d) { d = { text: "", chips: [], sending: false }; drafts.set(pid, d); }
      return d;
    }
    // park the shown draft and show the selected pane's whenever selection moves
    function syncDraft() {
      const sel = paneId();
      if (draftPane === sel) { updateSendState(); return; }
      if (draftPane && cInput) draftFor(draftPane).text = cInput.value;
      draftPane = sel;
      if (cInput) { cInput.value = draftPane ? draftFor(draftPane).text : ""; fitHeight(cInput); }
      renderRail();
    }
    function updateSendState() {
      if (!cSend) return;
      const d = draftPane ? drafts.get(draftPane) : null;
      const busy = !!(d && (d.sending || d.chips.some((c) => c.status === "uploading")));
      cSend.disabled = busy;
      cSend.title = busy ? (d.sending ? "sending…" : "waiting for the images to upload")
                         : "type the line + Enter";
    }
    async function imageSupport(pid) {
      const hit = supportCache.get(pid);
      if (hit && Date.now() - hit.at < SUPPORT_TTL_MS) return hit.sup;
      let sup = { enabled: false, reason: "could not check image support for this terminal" };
      try {
        const r = await fetch("/api/pane/" + encodeURIComponent(pid) + "/image_support",
                              { cache: "no-store" });
        const d = await r.json().catch(() => ({}));
        if (r.ok && d.ok) sup = d;
      } catch (e) { /* the refusal text above stands */ }
      supportCache.set(pid, { at: Date.now(), sup: sup });
      return sup;
    }

    function renderRail() {
      if (!cRail) return;
      const d = draftPane ? drafts.get(draftPane) : null;
      const chips = d ? d.chips : [];
      cRail.hidden = !chips.length;
      cRail.textContent = "";
      chips.forEach((c) => {
        const chip = el("div", "att-chip " + c.status);
        chip.title = c.status === "error" ? c.error : c.name;
        const img = document.createElement("img");
        img.alt = "";
        img.onerror = () => { img.classList.add("broken"); };   // an undecodable file: no icon
        img.src = c.thumb || c.objUrl || "";
        chip.appendChild(img);
        const meta = el("div", "att-meta");
        meta.appendChild(el("span", "att-name", c.name));
        const sub = c.status === "uploading" ? "uploading " + (c.pct || 0) + "%"
          : c.status === "error" ? c.error
          : (c.w && c.h ? c.w + "×" + c.h + " · " : "") + fmtBytes(c.bytes || (c.file && c.file.size) || 0);
        meta.appendChild(el("span", "att-sub", sub));
        chip.appendChild(meta);
        if (c.status === "uploading") {
          const bar = el("div", "att-bar");
          const fill = el("div", "att-fill");
          fill.style.width = (c.pct || 0) + "%";
          bar.appendChild(fill);
          chip.appendChild(bar);
        }
        const x = el("button", "att-x", "✕");
        x.type = "button";
        x.title = "remove this image from the message";
        x.setAttribute("aria-label", "remove " + c.name);
        x.addEventListener("click", () => removeChip(draftPane, c));
        chip.appendChild(x);
        cRail.appendChild(chip);
      });
      updateSendState();
    }
    function renderIfShown(pid) { if (pid === draftPane) renderRail(); }

    function removeChip(pid, c) {
      const d = drafts.get(pid);
      if (!d || d.sending) return;
      d.chips = d.chips.filter((x) => x !== c);
      if (c.xhr) { try { c.xhr.abort(); } catch (e) {} }
      if (c.objUrl) { URL.revokeObjectURL(c.objUrl); c.objUrl = ""; }
      if (c.id) {
        fetch("/api/pane/" + encodeURIComponent(pid) + "/attachments/" + encodeURIComponent(c.id),
              { method: "DELETE" }).catch(() => {});
      }
      renderIfShown(pid);
    }

    function uploadChip(pid, c, gesture) {
      const form = new FormData();
      form.append("files", c.file, c.name);
      const xhr = new XMLHttpRequest();
      c.xhr = xhr;
      xhr.open("POST", "/api/pane/" + encodeURIComponent(pid) + "/attachments?surface="
               + encodeURIComponent(surface) + "&gesture=" + encodeURIComponent(gesture));
      xhr.upload.onprogress = (e) => {
        if (!e.lengthComputable) return;
        c.pct = Math.min(99, Math.round(100 * e.loaded / e.total));
        renderIfShown(pid);
      };
      const done = (ok, body) => {
        c.xhr = null;
        const d = drafts.get(pid);
        const att = ok && body && body.ok && (body.attachments || [])[0];
        if (!d || d.chips.indexOf(c) < 0) {
          // removed while uploading: the stored copy is not part of any draft any more
          if (att) fetch("/api/pane/" + encodeURIComponent(pid) + "/attachments/" + att.id,
                         { method: "DELETE" }).catch(() => {});
          return;
        }
        if (att) {
          Object.assign(c, { status: "ready", id: att.id, thumb: att.thumbnail_url, pct: 100,
                             w: att.width, h: att.height, bytes: att.bytes });
        } else {
          c.status = "error";
          c.error = (body && body.error) || "upload failed";
          if (c.error.indexOf(c.name + ": ") === 0) c.error = c.error.slice(c.name.length + 2);
          if (pid === draftPane) setCStatus(c.name + ": " + c.error, "bad");
        }
        renderIfShown(pid);
      };
      xhr.onload = () => {
        let body = null;
        try { body = JSON.parse(xhr.responseText || "{}"); } catch (e) { body = null; }
        done(xhr.status === 200, body || { error: "upload failed (" + xhr.status + ")" });
      };
      xhr.onerror = () => done(false, { error: "network error while uploading" });
      xhr.onabort = () => { c.xhr = null; };
      xhr.send(form);
    }

    async function addImages(files, gesture) {
      const pid = paneId();
      if (!pid) { setCStatus("select a terminal first", "bad"); return; }
      syncDraft();
      const d = draftFor(pid);
      const imgs = files.filter((f) => f && IMAGE_TYPES.indexOf(f.type) >= 0);
      const skipped = files.length - imgs.length;
      if (skipped) setCStatus(skipped + " file" + (skipped > 1 ? "s" : "") + " skipped — only PNG, JPEG or WebP images can be attached", "bad");
      if (!imgs.length) return;
      // chips appear at once (with a local preview); the pane's support answer decides upload
      const chips = imgs.map((f) => {
        const c = { key: ++chipSeq, name: f.name || "screenshot.png", file: f, status: "uploading",
                    pct: 0, objUrl: URL.createObjectURL(f) };
        d.chips.push(c);
        return c;
      });
      renderIfShown(pid);
      const sup = await imageSupport(pid);
      // THE ceiling is the server's (one number for every agent); a CLI with a recorded failing
      // test also reports its own smaller `max_images`. No other count is consulted.
      const limits = sup.limits || {};
      const ceiling = limits.max_per_turn || Infinity;
      const perCli = sup.max_images || Infinity;
      const cap = Math.min(ceiling, perCli);
      let capped = null;
      chips.forEach((c) => {
        if (d.chips.indexOf(c) < 0) return;
        const pos = d.chips.filter((x) => x.status !== "error").indexOf(c);
        if (!sup.enabled) {
          c.status = "error"; c.error = sup.reason || "image paste not supported for this terminal yet";
        } else if (pos >= cap) {
          c.status = "error";
          c.error = perCli < ceiling
            ? sup.cli + " reads at most " + cap + " image" + (cap > 1 ? "s" : "")
              + " per message — remove this one and send it separately"
            : "at most " + cap + " images per message — remove this one (✕) or send the others first";
          capped = capped || c;
        } else if (limits.max_bytes && c.file.size > limits.max_bytes) {
          c.status = "error"; c.error = "larger than " + fmtBytes(limits.max_bytes);
        } else {
          uploadChip(pid, c, gesture);
        }
      });
      if (!sup.enabled && pid === draftPane) setCStatus(sup.reason, "bad");
      else if (capped && pid === draftPane) setCStatus(capped.name + ": " + capped.error, "bad");
      renderIfShown(pid);
    }

    async function sendComposer() {
      syncDraft();
      const pid = paneId();
      if (!pid) return;
      const d = draftFor(pid);
      if (d.sending) return;                                   // one click / Enter = one send
      const t = cInput ? cInput.value : "";
      const chips = d.chips.slice();
      if (chips.some((c) => c.status === "uploading")) { setCStatus("wait — an image is still uploading", "busy"); return; }
      if (chips.some((c) => c.status === "error")) { setCStatus("remove the image marked in red first (✕)", "bad"); return; }
      if (!t && !chips.length) { setCStatus("type something first", "bad"); return; }
      // ONE call, {text, enter:true}: the text→settle→Enter ordering lives SERVER-SIDE
      // (observatory/actions.py), where nothing can drop the Enter between them. The old
      // two-call shape (text, then {key:"enter"} from a 300 ms setTimeout) had silent skip
      // paths before the second call, and the dropped Enter left the text sitting in the
      // pane's composer — the merged-prompt bug measured live 2026-08-15 23:24–23:49
      // (run 2026-08-16_0001). The response also carries the submit verification, which the
      // page's send surfaces. With chips, the server builds the line from the stored images
      // (the client never sends a path).
      const body = { text: t, enter: true };
      if (chips.length) body.attachment_ids = chips.map((c) => c.id);
      d.sending = true;
      updateSendState();
      let res = { ok: false };
      // the page words its status lines from these hints (it knows nothing about images)
      const n = chips.length;
      const hints = !n ? undefined : {
        busy: "sending " + n + " image" + (n > 1 ? "s" : "") + "…",
        done: "sent ✓ — " + n + " image" + (n > 1 ? "s" : "") + (String(t).trim() ? "" : " (image-only turn)"),
        interact: true,
      };
      try { res = await sendToPane(body, hints); } finally { d.sending = false; }
      if (res && res.ok) {
        // clear ONLY what was sent: words typed while it was in flight stay
        if (draftPane === pid) { if (cInput && cInput.value === t) { cInput.value = ""; fitHeight(cInput); } }
        else if (d.text === t) d.text = "";
        d.chips = d.chips.filter((c) => chips.indexOf(c) < 0);
        chips.forEach((c) => { if (c.objUrl) URL.revokeObjectURL(c.objUrl); });
      } else if (res && res.d && res.d.image_unsupported) {
        supportCache.delete(pid);
      }
      renderIfShown(pid);
      updateSendState();
    }

    if (cSend) cSend.addEventListener("click", () => { sendComposer(); });
    if (cInput) {
      // Enter sends; Shift+Enter is left to the textarea (a new line in the message), and so is
      // an Enter that confirms an IME composition.
      cInput.addEventListener("keydown", (e) => {
        if (e.key !== "Enter" || e.shiftKey || e.isComposing) return;
        e.preventDefault();
        if (!e.repeat) sendComposer();
      });
      cInput.addEventListener("input", () => fitHeight(cInput));
      // PASTE on the composer only (never the terminal screen). Plain text is left to the
      // browser untouched; only a paste carrying image FILES is taken over, and its text part
      // (if any) is inserted exactly once.
      cInput.addEventListener("paste", (e) => {
        const cd = e.clipboardData;
        if (!cd) return;
        const files = [];
        Array.prototype.forEach.call(cd.items || [], (it) => {
          if (it.kind === "file" && IMAGE_TYPES.indexOf(it.type) >= 0) {
            const f = it.getAsFile();
            if (f) files.push(f);
          }
        });
        if (!files.length) return;
        e.preventDefault();
        const txt = cd.getData("text/plain") || "";
        // a file copied in a file manager also offers its own path/URI as text: not the
        // operator's words, so it is not inserted next to the chip it became
        const pathsOnly = txt.split(/\r?\n/).filter(Boolean).every((l) => /^(file:\/\/|\/)/.test(l.trim()));
        if (txt && !pathsOnly) { insertAtCursor(cInput, txt); fitHeight(cInput); }
        addImages(files, "paste");
      });
    }
    if (composer) {
      const hasFiles = (e) => !!(e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], "Files") >= 0);
      composer.addEventListener("dragover", (e) => {
        if (!hasFiles(e)) return;              // dragged text keeps its native behaviour
        e.preventDefault();
        e.dataTransfer.dropEffect = "copy";
        composer.classList.add("drop-on");
      });
      composer.addEventListener("dragleave", (e) => {
        if (!composer.contains(e.relatedTarget)) composer.classList.remove("drop-on");
      });
      composer.addEventListener("drop", (e) => {
        composer.classList.remove("drop-on");
        if (!hasFiles(e)) return;
        e.preventDefault();
        addImages(Array.prototype.slice.call(e.dataTransfer.files || []), "drop");
      });
    }
    if (cAttach && cFile) {
      cAttach.addEventListener("click", () => cFile.click());
      cFile.addEventListener("change", () => {
        addImages(Array.prototype.slice.call(cFile.files || []), "picker");
        cFile.value = "";
      });
    }

    return { syncDraft, sendComposer, addImages, renderRail, draftFor, removeChip,
             shownPane: () => draftPane };
  }

  window.AttachComposer = { mount: mount, IMAGE_TYPES: IMAGE_TYPES };
})();

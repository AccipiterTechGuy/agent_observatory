/* research.js — Research page: browse tree (left) + client-side markdown reader (right).
 *
 * Data comes from two read-only endpoints:
 *   GET /api/research/tree         → grouped listing of every research .md file
 *   GET /api/research/file?path=…  → { ok, path, name, content } for ONE .md file
 *
 * The "Research Main" hub also exposes a drag-drop upload (the page ONLY
 * renders a drop zone for ``kind === "hub"`` roots):
 *   POST /api/research/upload      → multipart; writes under Research_main/
 *
 * Markdown is rendered with the vendored marked (static/vendor/marked.min.js). marked
 * does NOT sanitize by default, so we neutralize every untrusted surface ourselves:
 *   - raw block/inline HTML in the md is ESCAPED (rendered as visible text, never live);
 *   - link/image URLs are scheme-checked (javascript:/data:/vbscript: → dropped);
 *   - code + text are escaped by marked's defaults.
 * The only HTML that reaches the DOM is what marked generates from markdown structure.
 */
(function () {
  "use strict";

  var marked = window.marked;

  // ------------------------------------------------------------------ sanitize
  function escHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }
  // Allow relative paths, anchors, and http/https/mailto only. Anything with a
  // different explicit scheme (javascript:, data:, vbscript:, file: …) is rejected.
  function safeUrl(href) {
    // Drop C0 control characters + DEL first: the browser's URL parser strips tab/newline anywhere
    // and controls at the ends, so "java\tscript:" or "\x01javascript:" would otherwise slip past
    // the scheme check below and still run as javascript:.
    var h = String(href == null ? "" : href).replace(/[\u0000-\u001f\u007f]/g, "").trim();
    var m = h.match(/^([a-z][a-z0-9+.\-]*):/i);
    if (m) {
      var s = m[1].toLowerCase();
      if (s !== "http" && s !== "https" && s !== "mailto") return null;
    }
    return h;
  }

  if (marked && marked.use) {
    marked.use({
      renderer: {
        html: function (tok) {
          var t = (tok && typeof tok === "object") ? tok.text : tok;
          return escHtml(t);
        },
        link: function (tok) {
          var url = safeUrl(tok.href);
          var inner = this.parser ? this.parser.parseInline(tok.tokens) : escHtml(tok.text);
          if (url === null) return inner;           // drop unsafe scheme, keep the text
          var title = tok.title ? ' title="' + escHtml(tok.title) + '"' : "";
          return '<a href="' + escHtml(url) + '"' + title +
                 ' target="_blank" rel="noopener noreferrer nofollow">' + inner + "</a>";
        },
        image: function (tok) {
          var url = safeUrl(tok.href);
          var alt = escHtml(tok.text || "");
          if (url === null) return alt;
          var title = tok.title ? ' title="' + escHtml(tok.title) + '"' : "";
          return '<img src="' + escHtml(url) + '" alt="' + alt + '"' + title + ' loading="lazy">';
        },
      },
    });
  }

  function renderMarkdown(src) {
    if (marked && marked.parse) return marked.parse(String(src == null ? "" : src));
    // Degraded fallback: no renderer available → show escaped text so nothing is lost.
    return "<pre>" + escHtml(src) + "</pre>";
  }

  // --------------------------------------------------------------------- helpers
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  var listEl = document.getElementById("rt-list");
  var searchEl = document.getElementById("rt-search");
  var statusEl = document.getElementById("rt-status");
  var crumbEl = document.getElementById("rr-crumb");
  var bodyEl = document.getElementById("rr-body");
  var placeholderEl = document.getElementById("rr-placeholder");
  var editorEl = document.getElementById("rr-editor");
  var editBtn = document.getElementById("rr-edit");
  var saveBtn = document.getElementById("rr-save");
  var cancelBtn = document.getElementById("rr-cancel");
  var noteEl = document.getElementById("rr-editnote");

  var fileButtons = [];       // every .rt-file button, for filtering + active state
  var activeBtn = null;

  // Editor state for the ONE currently-loaded file. The file is fetched exactly
  // once on open and once after a save — there is NO polling/interval re-read.
  var MAX_EDIT_BYTES = 2 * 1024 * 1024;   // 2 MiB — mirrors research_store.MAX_BYTES
  var cur = { path: null, raw: "", mtime: null, size: 0 };
  var editing = false;

  // --------------------------------------------------------------- tree building
  function makeFileLeaf(file, searchExtra) {
    var b = el("button", "rt-file");
    b.type = "button";
    b.dataset.path = file.path;
    b.dataset.search = ((file.label || "") + " " + (searchExtra || "")).toLowerCase();
    b.appendChild(el("span", "rt-file-ic", "📄"));
    b.appendChild(document.createTextNode(file.name || file.label || file.path));
    b.title = file.label || file.name || file.path;
    b.addEventListener("click", function () { openFile(file.path, b); });
    fileButtons.push(b);
    return b;
  }

  function makeCollapsible(titleText, dateText, startCollapsed, deletePath) {
    var node = el("div", "rt-node" + (startCollapsed ? " collapsed" : ""));
    node.dataset.key = deletePath || titleText || "";   // stable id so a re-render keeps it open
    var head = el("div", "rt-node-h");
    head.appendChild(el("span", "rt-caret", "▾"));
    var title = el("span", "rt-node-title", titleText);
    title.title = titleText;
    head.appendChild(title);
    if (dateText) head.appendChild(el("span", "rt-node-date", dateText));
    if (deletePath) {
      var del = el("button", "rt-del", "✕");
      del.type = "button";
      del.title = "delete this folder and its files";
      var armT = null;
      function disarm() {
        del.classList.remove("armed");
        del.textContent = "✕";
        del.title = "delete this folder and its files";
        if (armT) { clearTimeout(armT); armT = null; }
      }
      del.addEventListener("click", function (ev) {
        ev.stopPropagation();          // don't toggle the collapsible
        if (del.classList.contains("armed")) {     // SECOND click → confirm the delete
          disarm();
          deleteFolder(deletePath, titleText);
          return;
        }
        del.classList.add("armed");                // FIRST click → arm (accidental-click guard)
        del.textContent = "delete?";
        del.title = "click again to confirm — auto-cancels in 3s";
        armT = setTimeout(disarm, 3000);           // un-arm if not confirmed quickly
      });
      head.appendChild(del);
    }
    var children = el("div", "rt-children");
    head.addEventListener("click", function () { node.classList.toggle("collapsed"); });
    node.appendChild(head);
    node.appendChild(children);
    node._children = children;
    return node;
  }

  // After a tree re-render: re-highlight the open file, or — if it no longer exists (its folder
  // was just deleted) — say so instead of letting a later Save fail with a bare 403.
  function restoreActive() {
    if (!cur.path) { setActive(null); return; }
    var btn = fileButtons.filter(function (b) { return b.dataset.path === cur.path; })[0];
    if (btn) {
      setActive(btn);
      var node = btn.closest ? btn.closest(".rt-node") : null;
      if (node) node.classList.remove("collapsed");
      return;
    }
    setActive(null);
    if (editing) {
      if (saveBtn) saveBtn.disabled = true;      // keep the unsaved text; it has nowhere to go
      setNote("this file was deleted — copy your edits before leaving; Save is disabled", "err");
    } else {
      cur = { path: null, raw: "", mtime: null, size: 0 };
      if (editBtn) editBtn.hidden = true;
      setNote("this file no longer exists", "err");
    }
  }

  function deleteFolder(path, name) {
    // confirmation is the two-step "delete?" arm on the X button (see makeCollapsible)
    if (statusEl) statusEl.textContent = "Deleting \"" + (name || path) + "\"…";
    fetch("/api/research/delete", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: path }),
    }).then(function (r) { return r.json().catch(function () { return {}; }); })
      .then(function (d) {
        if (!d || !d.ok) window.alert("Delete failed: " + ((d && d.error) || "unknown"));
        load();                        // reconcile the tree against disk
      })
      .catch(function () { load(); });
  }

  function renderTree(groups) {
    listEl.textContent = "";
    fileButtons = [];
    var total = 0;

    (groups || []).forEach(function (g) {
      var group = el("div", "rt-group");
      group.dataset.key = g.key || "";
      group.dataset.kind = g.kind || (g.grouped ? "grouped" : "flat");
      var h = el("div", "rt-group-h");
      h.appendChild(el("span", null, g.label || g.key));
      var count = countGroupFiles(g);
      total += count;
      h.appendChild(el("span", "rt-count", count ? "(" + count + ")" : ""));
      group.appendChild(h);

      if (!g.present) {
        if (group.dataset.kind === "hub") {
          group.appendChild(el("div", "rt-empty",
            "hub not present yet — drop .md files or folders below to create it"));
        } else if (g.key === "research_crew" || g.key === "research_main") {
          group.appendChild(el("div", "rt-empty", "folder not present"));
        } else {
          group.appendChild(el("div", "rt-empty", "folder not present"));
        }
      } else if (group.dataset.kind === "grouped") {
        // research-crew sessions: one collapsible per <slug>_research_<date>
        var sessions = g.sessions || [];
        if (!sessions.length) {
          group.appendChild(el("div", "rt-empty", "no sessions yet"));
        }
        sessions.forEach(function (sess) {
          var node = makeCollapsible(sess.slug || sess.name, sess.date || "", true, sess.path);
          (sess.files || []).forEach(function (f) {
            node._children.appendChild(makeFileLeaf(f, (sess.slug || "") + " " + (sess.name || "")));
          });
          group.appendChild(node);
        });
      } else if (group.dataset.kind === "hub") {
        // personal-research hub: drag-drop target + collapsible per subfolder + (loose)
        group.appendChild(makeDropZone(g));
        var hgroups = g.groups || [];
        if (!hgroups.length) {
          group.appendChild(el("div", "rt-empty", "no files — drop .md / .txt to start"));
        }
        hgroups.forEach(function (hg) {
          var isLoose = hg.slug === "(loose)";
          var node = makeCollapsible(hg.slug || hg.name, "", !isLoose, isLoose ? null : hg.path);
          (hg.files || []).forEach(function (f) {
            node._children.appendChild(makeFileLeaf(f, hg.name || ""));
          });
          group.appendChild(node);
        });
      } else {
        // legacy flat root (kept for compat — none configured today)
        var files = g.files || [];
        if (!files.length) {
          group.appendChild(el("div", "rt-empty", "no files"));
        }
        files.forEach(function (f) { group.appendChild(makeFileLeaf(f, g.label)); });
      }
      listEl.appendChild(group);
    });

    if (statusEl) statusEl.textContent = total ? (total + " files") : "no research files";
    if (!fileButtons.length) {
      listEl.appendChild(el("div", "rt-empty", "No .md files found in the configured research roots."));
    }
  }

  function countGroupFiles(g) {
    if (!g.present) return 0;
    var kind = g.kind || (g.grouped ? "grouped" : "flat");
    if (kind === "grouped") {
      return (g.sessions || []).reduce(function (n, s) { return n + ((s.files || []).length); }, 0);
    }
    if (kind === "hub") {
      return (g.groups || []).reduce(function (n, hg) { return n + ((hg.files || []).length); }, 0);
    }
    return (g.files || []).length;
  }

  // ----------------------------------------------------------------- filtering
  function applyFilter() {
    var q = (searchEl.value || "").trim().toLowerCase();
    fileButtons.forEach(function (b) {
      b.hidden = q ? (b.dataset.search.indexOf(q) === -1) : false;
    });
    // Show a session/folder node only if it has a visible leaf; auto-expand on search.
    Array.prototype.forEach.call(listEl.querySelectorAll(".rt-node"), function (node) {
      var anyVisible = Array.prototype.some.call(
        node.querySelectorAll(".rt-file"), function (b) { return !b.hidden; });
      node.hidden = !anyVisible;
      if (q && anyVisible) node.classList.remove("collapsed");
    });
    // Hide a whole group when a query hides all of its files.
    Array.prototype.forEach.call(listEl.querySelectorAll(".rt-group"), function (group) {
      var anyVisible = Array.prototype.some.call(
        group.querySelectorAll(".rt-file"), function (b) { return !b.hidden; });
      group.hidden = q ? !anyVisible : false;
    });
  }

  // -------------------------------------------------------------- file loading
  function setActive(btn) {
    if (activeBtn) activeBtn.classList.remove("active");
    activeBtn = btn;
    if (btn) btn.classList.add("active");
  }

  function crumbFor(path) {
    crumbEl.textContent = "";
    var parts = String(path).split("/");
    var name = parts.pop();
    if (parts.length) crumbEl.appendChild(document.createTextNode(parts.join(" / ") + " / "));
    crumbEl.appendChild(el("b", null, name));
  }

  function wrapTables() {
    Array.prototype.forEach.call(bodyEl.querySelectorAll("table"), function (tbl) {
      if (tbl.parentNode && tbl.parentNode.classList.contains("md-table-wrap")) return;
      var wrap = el("div", "md-table-wrap");
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    });
  }

  var loadToken = 0;
  function openFile(path, btn) {
    if (!path) return;
    // Guard against silently discarding unsaved edits when switching files.
    if (editing && editorEl.value !== cur.raw) {
      if (!window.confirm("Discard unsaved edits?")) return;
    }
    exitEdit();
    setActive(btn || null);
    var mine = ++loadToken;
    crumbFor(path);
    setNote("");
    if (editBtn) editBtn.hidden = true;         // hidden until the file actually loads
    cur = { path: path, raw: "", mtime: null, size: 0 };
    placeholderEl.hidden = true;
    bodyEl.hidden = false;
    bodyEl.innerHTML = '<p style="color:var(--text-3)">Loading…</p>';
    try { location.hash = "f=" + encodeURIComponent(path); } catch (e) {}

    fetch("/api/research/file?path=" + encodeURIComponent(path), { cache: "no-store" })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
      .then(function (res) {
        if (mine !== loadToken) return;             // a newer click superseded this one
        if (!res.ok || !res.d || !res.d.ok) {
          var msg = (res.d && res.d.error) ? res.d.error : "could not load file";
          bodyEl.innerHTML = '<p style="color:var(--wait)">⚠ ' + escHtml(msg) + "</p>";
          return;
        }
        cur = { path: path, raw: String(res.d.content == null ? "" : res.d.content),
                mtime: res.d.mtime, size: res.d.size };
        bodyEl.innerHTML = renderMarkdown(cur.raw);
        wrapTables();
        if (editBtn) editBtn.hidden = false;        // a real file is loaded → editable
        bodyEl.scrollIntoView({ block: "start" });
        var reader = document.getElementById("research-reader");
        if (reader) reader.scrollTop = 0;
      })
      .catch(function (e) {
        if (mine !== loadToken) return;
        bodyEl.innerHTML = '<p style="color:var(--wait)">⚠ ' + escHtml(String(e)) + "</p>";
      });
  }

  // -------------------------------------------------------------- editor (view↔edit)
  function setNote(text, kind) {
    if (!noteEl) return;
    noteEl.textContent = text || "";
    noteEl.className = "rr-editnote" + (kind ? " " + kind : "");
  }

  function enterEdit() {
    if (!cur.path || editing) return;
    // Size cap: never slurp an oversized file into the textarea.
    var bytes = (typeof cur.size === "number" && cur.size >= 0)
      ? cur.size : byteLen(cur.raw);
    if (bytes > MAX_EDIT_BYTES) {
      setNote("file too large to edit here (" + fmtBytes(bytes) + " > 2 MB)", "err");
      return;
    }
    editing = true;
    editorEl.value = cur.raw;
    bodyEl.hidden = true;
    placeholderEl.hidden = true;
    editorEl.hidden = false;
    editBtn.hidden = true;
    saveBtn.hidden = false;
    cancelBtn.hidden = false;
    saveBtn.disabled = false;
    setNote("");
    editorEl.focus();
  }

  function exitEdit() {
    editing = false;
    editorEl.hidden = true;
    editorEl.value = "";
    if (saveBtn) saveBtn.hidden = true;
    if (cancelBtn) cancelBtn.hidden = true;
    if (editBtn) editBtn.hidden = !cur.path;
  }

  function cancelEdit() {
    // Restore the rendered view unchanged — no re-fetch (we still hold cur.raw).
    exitEdit();
    bodyEl.hidden = false;
    setNote("");
  }

  function saveEdit() {
    if (!editing || !cur.path) return;
    var text = editorEl.value;
    if (byteLen(text) > MAX_EDIT_BYTES) {
      setNote("too large to save (" + fmtBytes(byteLen(text)) + " > 2 MB)", "err");
      return;
    }
    saveBtn.disabled = true;
    setNote("saving…");
    fetch("/api/research/file", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: cur.path, content: text, base_mtime: cur.mtime }),
    })
      .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, status: r.status, d: d }; }); })
      .then(function (res) {
        saveBtn.disabled = false;
        if (!res.ok || !res.d || !res.d.ok) {
          var msg = (res.d && res.d.error) ? res.d.error : "save failed";
          setNote((res.status === 409 ? "⚠ " : "⚠ ") + msg, "err");
          return;
        }
        // Success: adopt the saved text + fresh mtime, re-render, leave edit mode.
        cur.raw = text;
        cur.mtime = res.d.mtime;
        if (typeof res.d.size === "number") cur.size = res.d.size;
        exitEdit();
        bodyEl.hidden = false;
        bodyEl.innerHTML = renderMarkdown(cur.raw);
        wrapTables();
        setNote("✓ saved", "ok");
      })
      .catch(function (e) {
        saveBtn.disabled = false;
        setNote("⚠ " + String(e), "err");
      });
  }

  function byteLen(s) {
    try { return new Blob([String(s == null ? "" : s)]).size; }
    catch (e) { return String(s == null ? "" : s).length; }
  }
  function fmtBytes(n) {
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
    return n + " B";
  }

  function openFromHash() {
    var m = (location.hash || "").match(/f=([^&]+)/);
    if (!m) return;
    var want;
    try { want = decodeURIComponent(m[1]); } catch (e) { return; }
    // The hash already reflects the open file — bail. openFile() sets location.hash
    // itself, so without this guard that write would fire hashchange → openFromHash
    // → openFile again, a SECOND identical GET for one click. (cur.path is set at the
    // top of openFile, before its fetch, so it is already `want` when this re-enters.)
    if (want === cur.path) return;
    var btn = fileButtons.filter(function (b) { return b.dataset.path === want; })[0];
    if (btn) {
      // expand any collapsed ancestors so the active leaf is visible
      var node = btn.closest ? btn.closest(".rt-node") : null;
      if (node) node.classList.remove("collapsed");
      openFile(want, btn);
      try { btn.scrollIntoView({ block: "nearest" }); } catch (e) {}
    }
  }

  // ----------------------------------------------------------------------- boot
  function load() {
    fetch("/api/research/tree", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (!data || !data.ok) throw new Error((data && data.error) || "tree failed");
        // A re-render (after upload/delete) used to drop the filter, the active highlight and every
        // expanded folder. Remember what was open, then put all three back.
        var expanded = {};
        Array.prototype.forEach.call(listEl.querySelectorAll(".rt-node:not(.collapsed)"),
          function (n) { if (n.dataset.key) expanded[n.dataset.key] = true; });
        renderTree(data.groups || []);
        Array.prototype.forEach.call(listEl.querySelectorAll(".rt-node"), function (n) {
          if (expanded[n.dataset.key]) n.classList.remove("collapsed");
        });
        restoreActive();
        applyFilter();
        openFromHash();
      })
      .catch(function (e) {
        listEl.textContent = "";
        listEl.appendChild(el("div", "rt-empty", "Failed to load research tree: " + String(e)));
        if (statusEl) statusEl.textContent = "error";
      });
  }

  // ---------------------------------------------------- drag-drop upload (hub)
  // Only the Research Main (hub) group shows a drop zone. Other groups ignore
  // drops — letting them fall through to the page (the default) is fine.
  var ALLOWED_EXTS = ["md", "txt", "markdown"];
  var MAX_FILE_BYTES = 2 * 1024 * 1024;       // per file (mirrors research_store.MAX_BYTES)
  var MAX_BODY_BYTES = 8 * 1024 * 1024;       // total drop

  function extOf(name) {
    var m = String(name || "").toLowerCase().match(/\.([^.]+)$/);
    return m ? m[1] : "";
  }

  // Walk a DataTransferItemList (folder drop) and yield File objects with
  // ``relativePath`` = the path under the dropped folder. The browser only
  // exposes ``webkitGetAsEntry`` on the items list (not on ``dataTransfer.files``).
  // Yields nothing for items that aren't files or folders.
  function walkEntry(entry, prefix) {
    if (!entry || !entry.isFile) return [];
    return new Promise(function (resolve) {
      entry.file(function (f) {
        // Older Chromium puts the path on file.webkitRelativePath; newer builds
        // require we build it from the entry chain. Construct it from prefix.
        var rel = (prefix ? prefix + "/" : "") + f.name;
        try { Object.defineProperty(f, "relativePath", { value: rel }); } catch (e) {}
        resolve([f]);
      }, function () { resolve([]); });
    });
  }

  function readDirEntries(dirEntry, prefix) {
    var reader = dirEntry.createReader();
    return new Promise(function (resolve, reject) {
      var all = [];
      var pump = function () {
        reader.readEntries(function (batch) {
          if (!batch.length) { resolve(all); return; }
          var pending = batch.map(function (sub) {
            if (sub.isFile) {
              return walkEntry(sub, prefix);
            } else if (sub.isDirectory) {
              return readDirEntries(sub, (prefix ? prefix + "/" : "") + sub.name);
            }
            return [];
          });
          Promise.all(pending).then(function (flat) {
            flat.forEach(function (arr) { arr.forEach(function (f) { all.push(f); }); });
            pump();
          }).catch(reject);
        }, function () { resolve(all); });
      };
      pump();
    });
  }

  function collectFromDataTransfer(dt) {
    // Prefer the items API (gives us folder trees via webkitGetAsEntry);
    // fall back to plain ``dataTransfer.files`` (single-file drops + browsers
    // without the items API).
    var items = dt.items || [];
    if (items && items.length && items[0] && typeof items[0].webkitGetAsEntry === "function") {
      var promises = [];
      for (var i = 0; i < items.length; i++) {
        var entry = items[i].webkitGetAsEntry ? items[i].webkitGetAsEntry() : null;
        if (!entry) continue;
        if (entry.isFile) {
          promises.push(walkEntry(entry, ""));
        } else if (entry.isDirectory) {
          promises.push(readDirEntries(entry, entry.name));
        }
      }
      return Promise.all(promises).then(function (flat) {
        var all = [];
        flat.forEach(function (arr) { arr.forEach(function (f) { all.push(f); }); });
        return all;
      });
    }
    var files = dt.files ? Array.prototype.slice.call(dt.files) : [];
    return Promise.resolve(files);
  }

  function readAsText(file) {
    return new Promise(function (resolve, reject) {
      var fr = new FileReader();
      fr.onload = function () { resolve(String(fr.result == null ? "" : fr.result)); };
      fr.onerror = function () { reject(fr.error || new Error("read failed")); };
      fr.readAsText(file);
    });
  }

  function buildMultipart(files) {
    var boundary = "----R" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
    var parts = [];
    files.forEach(function (item) {
      var name = item.file.name;
      var rel = item.rel || name;
      // Use a backslash-free, quote-escaped filename; CRLF per RFC 7578.
      var fn = String(name).replace(/"/g, "");
      parts.push("--" + boundary);
      parts.push('Content-Disposition: form-data; name="file"; filename="' + fn + '"');
      parts.push("X-Rel-Path: " + String(rel));
      parts.push("Content-Type: text/plain; charset=utf-8");
      parts.push("");
      parts.push(item.text);
      parts.push("");
    });
    parts.push("--" + boundary + "--");
    parts.push("");
    return { body: parts.join("\r\n"), boundary: boundary };
  }

  function fmtBytesShort(n) {
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
    return n + " B";
  }

  function makeDropZone(g) {
    var zone = el("div", "rt-drop");
    var label = el("div", "rt-drop-label",
      "📥 Drop .md / .txt files or a folder here to add to this hub");
    var status = el("div", "rt-drop-status");
    zone.appendChild(label);
    zone.appendChild(status);

    function setStatus(text, kind) {
      status.textContent = text || "";
      status.className = "rt-drop-status" + (kind ? " " + kind : "");
    }

    function doDrop(ev) {
      ev.preventDefault();
      ev.stopPropagation();
      zone.classList.remove("hot");
      var dt = ev.dataTransfer;
      if (!dt) { setStatus("no files detected", "err"); return; }
      setStatus("reading drop…");
      collectFromDataTransfer(dt).then(function (files) {
        if (!files.length) { setStatus("no files detected", "err"); return; }
        var accepted = [];
        var skipped = [];
        var totalBytes = 0;
        var fileTasks = files.map(function (f) {
          var ext = extOf(f.name);
          if (ALLOWED_EXTS.indexOf(ext) === -1) {
            skipped.push({ name: f.name, reason: "non-text extension: ." + (ext || "(none)") });
            return Promise.resolve(null);
          }
          if (f.size > MAX_FILE_BYTES) {
            skipped.push({ name: f.name, reason: "file too large (" + fmtBytesShort(f.size) + " > 2 MB)" });
            return Promise.resolve(null);
          }
          if (totalBytes + f.size > MAX_BODY_BYTES) {
            skipped.push({ name: f.name, reason: "upload too large (> 8 MB total)" });
            return Promise.resolve(null);
          }
          totalBytes += f.size;
          return readAsText(f).then(function (text) {
            accepted.push({ file: f, rel: (f.relativePath || f.name), text: text });
          });
        });
        Promise.all(fileTasks).then(function () {
          if (!accepted.length) {
            var msg = "skipped " + skipped.length + " file" + (skipped.length === 1 ? "" : "s");
            if (skipped.length) msg += " (" + (skipped[0].reason) +
              (skipped.length > 1 ? " +" + (skipped.length - 1) : "") + ")";
            setStatus(msg, "err");
            return;
          }
          setStatus("uploading " + accepted.length + " file" + (accepted.length === 1 ? "" : "s") + "…");
          var mp = buildMultipart(accepted);
          fetch("/api/research/upload", {
            method: "POST",
            headers: {
              "Content-Type": "multipart/form-data; boundary=" + mp.boundary,
            },
            body: mp.body,
          })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, status: r.status, d: d }; }); })
            .then(function (res) {
              if (!res.ok || !res.d || !res.d.ok) {
                setStatus("upload failed: " + ((res.d && res.d.error) || "server refused"), "err");
                return;
              }
              var w = (res.d.count_written | 0);
              var r2 = (res.d.count_rejected | 0);
              var txt = "uploaded " + w + " file" + (w === 1 ? "" : "s");
              if (r2) {
                var first = (res.d.rejected || [])[0];
                txt += " · skipped " + r2 + " (" + (first && first.reason ? first.reason : "rejected") +
                  (r2 > 1 ? " +" + (r2 - 1) : "") + ")";
              }
              setStatus(txt, r2 ? "warn" : "ok");
              load();        // re-fetch the tree so the new files appear
            })
            .catch(function (e) {
              setStatus("upload failed: " + String(e), "err");
            });
        });
      }).catch(function (e) {
        setStatus("read failed: " + String(e), "err");
      });
    }

    // Prevent the BROWSER from navigating to the file when the drop is missed
    // (the page is not the hub OR the user drops onto the body).
    zone.addEventListener("dragenter", function (ev) {
      ev.preventDefault(); zone.classList.add("hot");
    });
    zone.addEventListener("dragover", function (ev) {
      ev.preventDefault();
      try { ev.dataTransfer.dropEffect = "copy"; } catch (e) {}
    });
    zone.addEventListener("dragleave", function (ev) {
      // dragleave fires for child elements too — only un-highlight when we leave the zone itself
      if (ev.target === zone) zone.classList.remove("hot");
    });
    zone.addEventListener("drop", doDrop);

    return zone;
  }

  // Page-wide drop guard: catch drops OUTSIDE the hub zone and refuse them,
  // so the browser doesn't navigate to a dropped .md and lose the page.
  window.addEventListener("dragover", function (ev) { ev.preventDefault(); });
  window.addEventListener("drop", function (ev) {
    if (!ev.target || !ev.target.closest || !ev.target.closest(".rt-drop")) {
      ev.preventDefault();
    }
  });

  if (searchEl) searchEl.addEventListener("input", applyFilter);
  if (editBtn) editBtn.addEventListener("click", enterEdit);
  if (saveBtn) saveBtn.addEventListener("click", saveEdit);
  if (cancelBtn) cancelBtn.addEventListener("click", cancelEdit);
  // Ctrl/Cmd+S saves while editing; Esc cancels.
  if (editorEl) editorEl.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && (e.key === "s" || e.key === "S")) {
      e.preventDefault(); saveEdit();
    } else if (e.key === "Escape") {
      e.preventDefault(); cancelEdit();
    }
  });
  window.addEventListener("hashchange", openFromHash);
  load();
})();

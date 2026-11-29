/* hologramchat_tab.js — the HologramChat nav tab activates the DESKTOP app.
 *
 * HologramChat is the native desktop app now (floating heads + the Station).
 * Clicking the tab (any page that includes the shared navbar) asks the browser
 * to open `hologramchat://station?nonce=<random>`. The OS hands that link to
 * the registered handler, which delivers it to the ONE running instance (or
 * starts one) — this page never runs a command and the server never launches
 * anything.
 *
 * Proof, not hope: the app records the nonce of the activation it actually
 * performed; we poll the read-only /api/head_station/status?nonce= until it
 * echoes ours in Station mode. Otherwise we say exactly what is missing
 * (not installed / link handler not registered / the browser did not hand the
 * link over — e.g. its first-use permission prompt is still open).
 *
 * Modified clicks (middle, Ctrl/Cmd/Shift) keep the plain href (/talk), which is
 * the activation + setup page.
 *
 * Heads or Station (operator, 2026-11-14): most people want only the floating
 * heads, so a link marked data-hologramchat="ask" (the nav tab, the Settings
 * button) opens a small pop-up with two picture buttons, Heads first. Picking
 * one activates hologramchat://heads or hologramchat://station from inside that
 * click, so the browser still sees a user activation. Esc or a click outside
 * closes it. data-hologramchat="station" / "heads" still go straight there.
 */
(function () {
  "use strict";
  if (window.__hologramchatTab) return;
  window.__hologramchatTab = true;

  var CSS =
    ".hc-toast{position:fixed;right:18px;bottom:18px;z-index:99999;max-width:420px;" +
    "background:#11151c;color:#ccd5e3;border:1px solid #3a465b;border-radius:10px;" +
    "box-shadow:0 10px 30px rgba(0,0,0,.45);padding:12px 14px;font:13px/1.45 system-ui,sans-serif}" +
    ".hc-toast b{color:#f2f5fa}.hc-toast .hc-t-title{display:flex;gap:8px;align-items:center;" +
    "font-weight:700;color:#f2f5fa;margin-bottom:4px}.hc-toast .hc-dot{width:8px;height:8px;" +
    "border-radius:50%;background:#5aa6ff;flex:none}.hc-toast.ok .hc-dot{background:#38d99a}" +
    ".hc-toast.warn .hc-dot{background:#ffb454}.hc-toast.bad .hc-dot{background:#ff6b6b}" +
    ".hc-toast.ok{border-color:rgba(56,217,154,.55)}.hc-toast.warn{border-color:rgba(255,180,84,.6)}" +
    ".hc-toast.bad{border-color:rgba(255,107,107,.6)}.hc-toast a{color:#5aa6ff}" +
    ".hc-toast .hc-x{margin-left:auto;background:none;border:0;color:#aab4c6;cursor:pointer;font-size:14px}" +
    // the Heads / Station pop-up (same palette as the toast; explicit sizes so a
    // page's own button rules cannot reshape it)
    ".hc-pick{position:fixed;z-index:99998;width:300px;max-width:calc(100vw - 16px);box-sizing:border-box;" +
    "background:#11151c;color:#ccd5e3;border:1px solid #3a465b;border-radius:10px;" +
    "box-shadow:0 10px 30px rgba(0,0,0,.45);padding:10px;font:13px/1.45 system-ui,sans-serif;text-align:left}" +
    ".hc-pick-head{color:#aab4c6;margin:0 2px 8px}" +
    ".hc-pick-btn{display:flex;align-items:center;gap:12px;width:100%;height:auto;min-height:0;" +
    "box-sizing:border-box;margin:0 0 8px;padding:8px 10px;background:transparent;color:inherit;" +
    "font:inherit;line-height:inherit;text-align:left;text-transform:none;letter-spacing:normal;" +
    "border:1px solid #3a465b;border-radius:8px;cursor:pointer}" +
    ".hc-pick-btn:last-child{margin-bottom:0}" +
    ".hc-pick-btn:hover{background:#18202b;border-color:#5a6a85}" +
    ".hc-pick-btn.rec{border-color:rgba(90,166,255,.75)}.hc-pick-btn.rec:hover{border-color:#5aa6ff}" +
    ".hc-pick-btn:focus-visible{outline:2px solid #5aa6ff;outline-offset:2px}" +
    ".hc-pick-th{flex:none;width:80px;height:60px;border-radius:6px;background:#05070b;display:flex;" +
    "align-items:center;justify-content:center;overflow:hidden;border:1px solid #2a3344}" +
    ".hc-pick-th img{display:block;max-width:none}" +
    ".hc-pick-txt{display:flex;flex-direction:column;min-width:0}" +
    ".hc-pick-txt b{color:#f2f5fa;font-size:14px;font-weight:600}" +
    ".hc-pick-txt span{color:#aab4c6;font-size:12px}";

  var toastEl = null, hideTimer = 0;

  function ensureCss() {
    if (document.getElementById("hc-toast-css")) return;
    var st = document.createElement("style");
    st.id = "hc-toast-css";
    st.textContent = CSS;
    document.head.appendChild(st);
  }

  function toast(kind, title, html, sticky) {
    ensureCss();
    if (!toastEl) {
      toastEl = document.createElement("div");
      toastEl.setAttribute("role", "status");
      toastEl.setAttribute("aria-live", "polite");
      document.body.appendChild(toastEl);
    }
    toastEl.className = "hc-toast " + (kind || "");
    toastEl.id = "hologramchat-toast";
    toastEl.dataset.state = kind || "pending";
    toastEl.innerHTML = '<div class="hc-t-title"><span class="hc-dot"></span><span></span>' +
      '<button class="hc-x" aria-label="Dismiss">✕</button></div><div class="hc-t-body"></div>';
    toastEl.querySelector(".hc-t-title span:nth-child(2)").textContent = title;
    toastEl.querySelector(".hc-t-body").innerHTML = html || "";
    toastEl.querySelector(".hc-x").onclick = function () { toastEl.remove(); toastEl = null; };
    clearTimeout(hideTimer);
    if (!sticky) hideTimer = setTimeout(function () { if (toastEl) { toastEl.remove(); toastEl = null; } }, 6000);
  }

  function nonce() {
    var a = new Uint8Array(9);
    (window.crypto || window.msCrypto).getRandomValues(a);
    return Array.prototype.map.call(a, function (b) { return ("0" + b.toString(16)).slice(-2); }).join("");
  }

  function getStatus(n) {
    return fetch("/api/head_station/status" + (n ? "?nonce=" + encodeURIComponent(n) : ""),
      { cache: "no-store" }).then(function (r) { return r.json(); });
  }

  function explain(st) {
    if (!st || !st.installed) {
      return ["bad", "HologramChat desktop app is not installed",
        'The desktop app has to be installed once. <a href="/talk">Open setup</a>.'];
    }
    if (!(st.url_handler || {}).registered) {
      return ["bad", "HologramChat link handler is not registered",
        'This browser has nothing to hand <code>hologramchat:</code> links to. ' +
        '<a href="/talk">Open setup</a> to register it.'];
    }
    return ["warn", "The browser did not hand the link to HologramChat",
      "If the browser is asking whether to open the HologramChat link, allow it " +
      "(and tick “always”). Otherwise use the app’s gear button, or " +
      '<a href="/talk">open setup</a>.'];
  }

  // Exposed for the /talk activation page's own button.
  window.hologramchatActivate = function (target) {
    target = target === "heads" ? "heads" : "station";
    var n = nonce();
    toast("", "Opening HologramChat " + (target === "station" ? "Station" : "heads") + "…",
      "Asking your desktop to switch the running app — or start it.", true);
    // Must run inside the click (user activation); the browser owns any prompt.
    window.location.href = "hologramchat://" + target + "?nonce=" + n;
    var t0 = Date.now();
    (function poll() {
      getStatus(n).then(function (st) {
        var act = st.activation || {}, pres = st.presentation || {};
        var confirmed = target === "station" ? act.confirmed :
          ((pres.activation || {}).nonce === n && pres.mode === "heads");
        if (confirmed) {
          toast("ok", target === "station" ? "HologramChat Station is open" : "HologramChat heads are showing",
            "On your desktop (app pid <b>" + Number(st.pid) + "</b>). This tab stays where it is.",
            false);
          document.dispatchEvent(new CustomEvent("hologramchat:activated", { detail: st }));
          return;
        }
        if (Date.now() - t0 > 12000) {
          var e = explain(st);
          toast(e[0], e[1], e[2], true);
          document.dispatchEvent(new CustomEvent("hologramchat:failed", { detail: st }));
          return;
        }
        setTimeout(poll, 400);
      }).catch(function (err) {
        // the body is HTML (explain() links to /talk): an error message is text, so escape it
        toast("bad", "Could not read HologramChat status", String(err && err.message || err)
          .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"), true);
      });
    })();
  };

  // ------------------------------------------------------------ Heads or Station
  // The pictures carry this script's own ?v= so a new release refreshes them.
  var ASSET_Q = (function () {
    var s = (document.currentScript && document.currentScript.src) || "";
    var q = s.indexOf("?");
    return q < 0 ? "" : s.slice(q);
  })();
  var CHOICES = [
    { target: "heads", title: "Heads", sub: "Floating talking heads only",
      img: "heads.webp", w: 54, h: 54 },
    { target: "station", title: "Station", sub: "Full window, chat and settings",
      img: "station.webp", w: 80, h: 60 },
  ];
  var pickEl = null, pickAnchor = null;

  function placePicker() {
    if (!pickEl || !pickAnchor) return;
    var r = pickAnchor.getBoundingClientRect();
    var vw = document.documentElement.clientWidth, vh = window.innerHeight;
    var w = pickEl.offsetWidth, h = pickEl.offsetHeight;
    var top = r.bottom + 6;
    if (top + h > vh - 8 && r.top - h - 6 >= 8) top = r.top - h - 6;   // no room below: above
    pickEl.style.left = Math.max(8, Math.min(r.left, vw - w - 8)) + "px";
    pickEl.style.top = Math.max(8, top) + "px";
  }

  function onPickOutside(ev) {
    if (!pickEl) return;
    if (pickEl.contains(ev.target) || (pickAnchor && pickAnchor.contains(ev.target))) return;
    closePicker(false);
  }

  function onPickKey(ev) {
    if (!pickEl) return;
    if (ev.key === "Escape") {
      ev.preventDefault();
      closePicker(true);
      return;
    }
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      var btns = Array.prototype.slice.call(pickEl.querySelectorAll("button"));
      var i = btns.indexOf(document.activeElement);
      if (i < 0) return;
      ev.preventDefault();
      btns[(i + (ev.key === "ArrowDown" ? 1 : btns.length - 1)) % btns.length].focus();
    }
  }

  function closePicker(refocus) {
    if (!pickEl) return;
    pickEl.remove();
    pickEl = null;
    document.removeEventListener("pointerdown", onPickOutside, true);
    document.removeEventListener("keydown", onPickKey, true);
    window.removeEventListener("resize", placePicker);
    window.removeEventListener("scroll", placePicker, true);
    if (pickAnchor) {
      pickAnchor.setAttribute("aria-expanded", "false");
      if (refocus) pickAnchor.focus();
    }
    pickAnchor = null;
  }

  function openPicker(a) {
    if (pickEl && pickAnchor === a) { closePicker(false); return; }   // second click closes
    closePicker(false);
    ensureCss();
    pickAnchor = a;
    pickEl = document.createElement("div");
    pickEl.className = "hc-pick";
    pickEl.id = "hologramchat-pick";
    pickEl.setAttribute("role", "dialog");
    pickEl.setAttribute("aria-label", "Open HologramChat as");
    var head = document.createElement("div");
    head.className = "hc-pick-head";
    head.textContent = "Open HologramChat as";
    pickEl.appendChild(head);
    CHOICES.forEach(function (c, i) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "hc-pick-btn" + (i === 0 ? " rec" : "");
      b.setAttribute("data-target", c.target);
      b.innerHTML = '<span class="hc-pick-th"><img alt="" decoding="async"></span>' +
        '<span class="hc-pick-txt"><b></b><span></span></span>';
      var img = b.querySelector("img");
      img.width = c.w;
      img.height = c.h;
      img.src = "/static/hologramchat_pick/" + c.img + ASSET_Q;
      b.querySelector("b").textContent = c.title;
      b.querySelector(".hc-pick-txt span").textContent = c.sub;
      b.addEventListener("click", function () {
        closePicker(false);
        window.hologramchatActivate(c.target);   // inside this click: user activation kept
      });
      pickEl.appendChild(b);
    });
    document.body.appendChild(pickEl);
    a.setAttribute("aria-expanded", "true");
    placePicker();
    document.addEventListener("pointerdown", onPickOutside, true);
    document.addEventListener("keydown", onPickKey, true);
    window.addEventListener("resize", placePicker);
    window.addEventListener("scroll", placePicker, true);
    pickEl.querySelector("button").focus({ preventScroll: true });
  }

  document.addEventListener("click", function (ev) {
    var a = ev.target && ev.target.closest ? ev.target.closest("a[data-hologramchat]") : null;
    if (!a) return;
    if (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
    ev.preventDefault();
    var want = a.getAttribute("data-hologramchat") || "station";
    if (want === "ask") openPicker(a);
    else window.hologramchatActivate(want);
  });
})();

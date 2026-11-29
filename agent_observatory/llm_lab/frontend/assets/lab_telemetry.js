"use strict";
/*
+==============================================================================+
|            LLM LAB V2 — VRAM GAUGE & HEADER TELEMETRY MODULE                 |
|                            js/lab_telemetry.js                               |
+==============================================================================+
|  Target Production Path: llm_lab/frontend/assets/lab_telemetry.js            |
|                                                                              |
|  Encapsulates visual telemetry enhancements so core lab.js remains clean:    |
|    - updateVramGauge(statusBody, currentModelObj)                            |
|    - updateTopHeader(currentModelObj)                                        |
|    - updateRuntimePills(statusBody)                                          |
|    - updateThinkBadge()                                                      |
+==============================================================================+
*/

(function initLabTelemetry() {
  const $ = (id) => document.getElementById(id);

  // A finite number, or null for anything the API could not answer (missing key, null,
  // NaN/Infinity, a non-numeric string). Telemetry must never invent an allocation from these.
  function finite(v) {
    if (v == null) return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function updateVramGauge(body, cur) {
    const vf = finite(body && body.vram_free_mib);
    const vt = finite(body && body.vram_total_mib);
    const reqRaw = finite(cur && cur.vram_mib);
    const reqMib = reqRaw != null && reqRaw > 0 ? reqRaw : 0;

    const usedBar = $("vram-bar-used");
    const reqBar = $("vram-bar-req");
    const fitBadge = $("vram-fit-status");
    const reqLabel = $("vram-req-label");
    if (!usedBar || !reqBar || !fitBadge || !reqLabel) return;

    reqLabel.textContent = reqMib > 0 ? `Req: ${reqMib} MiB` : "Req: —";

    // Unknown (missing/null/nonfinite, zero total, negative free, or free > total): no bar, no
    // fabricated "active" footprint — the operator sees an unavailable label and neutral bars.
    if (vf == null || vt == null || vt <= 0 || vf < 0 || vf > vt) {
      usedBar.style.width = "0%";
      reqBar.style.width = "0%";
      usedBar.classList.remove("high-pressure");
      fitBadge.textContent = "VRAM telemetry unavailable";
      fitBadge.className = "vram-fit-badge";
      return;
    }

    const usedMib = Math.max(0, vt - vf);
    const usedPct = Math.max(0, Math.min(100, Math.round((usedMib / vt) * 100)));
    usedBar.style.width = usedPct + "%";

    const isSelectedActive = !!(body && body.running && cur && body.active_model_id === cur.id);
    if (isSelectedActive) {
      usedBar.classList.remove("high-pressure");
      reqBar.style.width = "0%";
      fitBadge.textContent = `● ${usedMib} MiB active`;
      fitBadge.className = "vram-fit-badge fit-ok";
    } else if (reqMib > 0) {
      const fits = vf >= reqMib;
      const reqPct = Math.max(0, Math.min(100 - usedPct, Math.round((reqMib / vt) * 100)));
      reqBar.style.width = reqPct + "%";
      usedBar.classList.toggle("high-pressure", !fits);
      if (fits) {
        fitBadge.textContent = `✓ +${vf - reqMib} MiB free`;
        fitBadge.className = "vram-fit-badge fit-ok";
      } else {
        fitBadge.textContent = `⚠ ${usedMib} MiB used`;
        fitBadge.className = "vram-fit-badge fit-warn";
      }
    } else {
      usedBar.classList.toggle("high-pressure", usedPct > 85);
      reqBar.style.width = "0%";
      fitBadge.textContent = `${usedPct}% GPU VRAM allocated`;
      fitBadge.className = "vram-fit-badge";
    }
  }

  function updateTopHeader(cur) {
    const engPill = $("model-engine-pill");
    if (engPill) {
      if (cur && cur.engine) {
        const isVllm = cur.engine === "vllm";
        engPill.textContent = isVllm ? "vLLM" : "llama.cpp";
        engPill.className = "engine-pill" + (isVllm ? "" : " llamacpp");
      } else {
        engPill.className = "engine-pill hidden";
      }
    }
    const tEl = $("inp-temp"), pEl = $("inp-topp"), mEl = $("inp-maxtok");
    // A missing/garbled control shows "—" instead of a NaN the operator cannot read.
    const tNum = finite(tEl && tEl.value);
    const pNum = finite(pEl && pEl.value);
    const mNum = finite(mEl && mEl.value);
    const tVal = tNum == null ? "—" : tNum.toFixed(2);
    const pVal = pNum == null ? "—" : pNum.toFixed(2);
    const mVal = mNum == null ? "—" : String(mNum);
    if ($("samp-summary-pill")) $("samp-summary-pill").textContent = `T ${tVal} · P ${pVal} · ${mVal}`;
  }

  function updateRuntimePills(body) {
    const rtPill = $("mh-runtime-pill");
    const compPill = $("composer-state-pill");
    if (!body) {
      if (rtPill) {
        rtPill.textContent = "backend unreachable";
        rtPill.className = "mh-chip subtle";
      }
      if (compPill) {
        compPill.textContent = "Backend Unreachable";
        compPill.className = "composer-pill offline";
      }
      return;
    }
    const running = !!body.running, ready = !!body.ready;
    if (rtPill) {
      if (ready) {
        rtPill.textContent = "● server ready";
        rtPill.className = "mh-chip online";
      } else if (running) {
        rtPill.textContent = "◌ starting engine…";
        rtPill.className = "mh-chip subtle";
      } else {
        rtPill.textContent = "server stopped";
        rtPill.className = "mh-chip subtle";
      }
    }
    if (compPill) {
      if (ready) {
        compPill.textContent = "● Engine Ready";
        compPill.className = "composer-pill ready";
      } else if (running) {
        compPill.textContent = "◌ Engine Starting…";
        compPill.className = "composer-pill";
      } else {
        compPill.textContent = "Engine Stopped — Click Start in sidebar";
        compPill.className = "composer-pill offline";
      }
    }
  }

  function updateThinkBadge() {
    const badge = $("think-char-badge");
    const th = $("thinking");
    if (!badge || !th) return;
    const len = (th.textContent || "").length;
    badge.textContent = len > 0 ? `${len} chars captured` : "trace idle";
  }

  window.LabTelemetry = {
    updateVramGauge,
    updateTopHeader,
    updateRuntimePills,
    updateThinkBadge
  };
})();

// HoloVoice — the head-voice RULE shared by the HGC Gallery (and anything else that has to show
// what a head will say with). Nothing in a browser speaks or listens any more: the browser
// HologramChat (talk.html + startTalk, with its mic capture, playback channels and Settings
// localStorage keys) was RETIRED on 2026-10-30 — conversation, microphone and playback belong to
// the desktop app (agent_observatory/heads). What survives here is pure:
//
//   resolveVoicePick({engine, voices}) -> {engine, voice}   the head's pick FOR THAT ENGINE, or ""
//   globalVoicePick(settings)          -> {engine}           the server-owned speaking engine
//   loadVoiceSettings()                -> Promise<settings>  GET /api/heads/voice_settings
//
// The speaking engine is ONE server-owned preference (operator_settings `holo` block, written by
// Observatory Settings and by the Station's Settings tab); the desktop app reads the same value.
// It never comes from this browser's storage — the old `holo_tts_engine` key is migration input
// only (web Settings imports it once and removes it).
(function () {
  "use strict";
  var TTS_ENGINES = ["kokoro", "chatterbox"];

  // ---- THE PRECEDENCE ------------------------------------------------------------------------
  // A head's voice pick is stored PER ENGINE in head.json ("voice": {kokoro: "<id>",
  // chatterbox: "<id>"}, set in the HGC Gallery), so what a lane asks /speak for is:
  //
  //     the head's pick FOR THE SELECTED ENGINE  >  (kokoro only) the engine's concrete default
  //
  // Chatterbox has no default voice: an empty pick there is a SETUP state the caller must show,
  // never a substitute. PURE (no storage, no DOM) so the rule is testable on its own.
  function resolveVoicePick(pick) {
    pick = pick || {};
    var engine = String(pick.engine || "").toLowerCase();
    var voices = pick.voices || {};
    var voice = (engine && typeof voices[engine] === "string") ? voices[engine] : "";
    return { engine: engine, voice: voice };
  }

  // The selected speaking engine out of a /api/heads/voice_settings payload. "" when the payload
  // is missing or names no known engine — the caller says "unknown", it never guesses kokoro.
  function globalVoicePick(settings) {
    var e = String(((settings || {}).tts_engine) || "").toLowerCase();
    return { engine: TTS_ENGINES.indexOf(e) >= 0 ? e : "" };
  }

  function loadVoiceSettings() {
    return fetch("/api/heads/voice_settings", { cache: "no-store" })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) {
          if (!r.ok || !d || d.ok === false) throw new Error((d && d.error) || ("HTTP " + r.status));
          return d;
        });
      });
  }

  window.HoloVoice = {
    TTS_ENGINES: TTS_ENGINES.slice(),
    resolveVoicePick: resolveVoicePick,
    globalVoicePick: globalVoicePick,
    loadVoiceSettings: loadVoiceSettings,
  };
})();

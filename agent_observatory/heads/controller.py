"""StationController — the ONE controller/state owner shared by floaters + Station.

Card C: "Floaters and Station share ONE controller/state per lane." Everything
observable (voice state, phase, visibility, pending work) lives here; the
overlays and the Station window are dumb views that get told to refresh.

Backend facts this talks to (the heads API, agent_observatory/docs/heads_api.md):
  GET  /api/heads/assignments -> {ok, heads:[{slug,name,voices{engine:id},avatar_url,...}],
                                  assignments:{cli, local_llm}}
  GET  /api/heads/sessions    -> {terminals:[{pane_id,title,agent_kind,visual_state,
                                  talk_kind,dead,active,...}]}
  voice sidecar :8178         -> /tts_health {available, engine}, /speak, /transcribe
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

from .platform import ui_dispatcher

GLib = ui_dispatcher()  # Linux retains GLib; macOS uses a serial controller queue.

from .config import state_dir
from .session import ASSIGNMENTS, SESSIONS, VOICE_SETTINGS
from .transcript import (ERROR, REPLY, SPOKEN, SYSTEM, YOU,
                         LaneTranscript)

log = logging.getLogger("heads.controller")

LANE_KEYS = {"cli": ("cli", "agent"), "local_llm": ("local_llm", "baker", "local")}
PHASE_MAP = {"idle": "idle", "working": "working", "thinking": "thinking",
             "long_idle": "sleeping", "waiting": "thinking", "asking": "thinking",
             "running": "working", "busy": "working", "done": "idle",
             "sleeping": "sleeping", "talking": "talking",
             # the observatory's "finished": a turn that did real work just settled; it holds
             # for FINISHED_DISPLAY_S (12 s) then reads "idle". The head shows it as a smile.
             "finished": "finished"}


def _get_json(url: str, timeout: float = 5.0):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if r.status != 200:
            raise RuntimeError(f"{url} -> {r.status}")
        return json.loads(r.read().decode("utf-8"))


# The canonical HologramChat speech settings live in the Observatory's operator settings
# (GET /api/heads/assignments carries them as "voice_settings"; POST
# /api/heads/voice_settings writes them through the same operator settings store). These are the shipped defaults, used only until the first answer arrives.
SPEECH_DEFAULTS = {"tts_engine": "kokoro", "stt_engine": "", "silence_ms": 3000}


class Lane:
    def __init__(self, lane_id: str):
        self.lane_id = lane_id
        self.head_slug = ""
        self.head_name = ""
        self.voices = {}                # the head's per-engine voice map (HGC Gallery)
        self.voice = ""                 # voices[selected engine] — the request resolves again
        self.pane_id = ""
        self.pane_title = ""
        self.agent_phase = "idle"       # from the terminals feed
        self.voice_phase = ""           # "talking" while TTS plays (wins)
        self.voice_state = "idle"       # button feedback: idle|listening|recording|
                                        # transcribing|thinking|error|muted
        self.channel_on = False
        self.last_spoke = {}            # engine/voice/error truth of last utterance
        self.engine = ""                # local lane: last baker engine truth
        self.chat_session = ""          # local lane: conversation/session identity
        self.status = ""                # short human status line for Station
        self.unavailable_pane = ""      # selected pane the feed reported missing
                                        # (its capture/speech is cancelled ONCE)
        self.last_send = None           # dict(pane_id,text,captured_at)
        self.last_outcome = {}          # latest speech outcome (audio._speech_outcome)

    def phase(self) -> str:
        if self.voice_phase == "talking":
            return "talking"
        return PHASE_MAP.get(self.agent_phase, "idle")


class StationController:
    """Shared state + actions for all lanes and views (floaters, Station, hotkeys,
    and the audio engine once wired). Views attach; nothing else mutates lanes."""

    def __init__(self, config, on_lane_state=None):
        self.cfg = config
        self.lanes = {lid: Lane(lid) for lid in ("cli", "local_llm")}
        self.overlays = {}              # lane_id -> HeadOverlay (head mode)
        self.station: "Optional[Any]" = None    # StationWindow (created on demand)
        # Exactly ONE presentation is active: "heads" (transparent floaters) or
        # "station" (the full HologramChat window with its heads locked in its
        # layout). Both are views over this controller; switching never touches
        # capture, sends, transcripts or speech.
        self.mode = "heads"
        self.station_heads = {}         # lane_id -> StationHead (station mode)
        self.last_activation = {}       # {"cmd","nonce","source","at","mode"}
        self.ipc = None                 # ipc.ControlServer (wired in app.main)
        self._quitting = False
        self.audio: "Optional[Any]" = None      # AudioEngine (wired in app.main)
        self.client: "Optional[Any]" = None     # TalkClient (wired in app.main)
        self.hotkeys: "Optional[Any]" = None    # HotkeyManager (milestone 3)
        self._on_lane_state = on_lane_state
        # Model/state writes can arrive from audio, TTS and reply-poller
        # workers, but every GTK and WebKit call must run on the thread that
        # created the controller. dispatch_ui coalesces high-rate state (for
        # example mouth RMS) so workers do not enqueue an idle for every
        # audio frame.
        self._ui_thread_id = threading.get_ident()
        self._ui_dispatch_lock = threading.Lock()
        self._ui_pending = {}
        self._ui_scheduled = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.services_ok = {"observatory": None, "sidecar": None}
        self.last_lane_touched = "cli"
        self._last_head_slugs = {}
        self._epoch = {lid: 0 for lid in ("cli", "local_llm")}
        # The sidecar's IMPLICIT default engine (/tts_health.engine) — what an engine-less
        # request would get. Reported only; never the operator's choice (speech_pref is).
        self.tts_active_engine = ""
        # The canonical speech settings from the Observatory (empty until the first poll).
        self.voice_settings: dict = {}
        self.flow = None                # VoiceFlow (set by app wiring)
        # Card §4: the timing journal replaces the old single-dict `_latency`
        # markers (whose names did not describe what was measured). Every event
        # is timestamped from one process/clock and retained as raw JSONL.
        from .timing import TimingJournal
        self._latency = {}
        self._latency_t0 = None
        self.journal = TimingJournal(
            os.path.join(state_dir(), "timing", "round_trips.jsonl")
            if state_dir else "")
        # Card §1: the transcript is MODEL state, not widget state. It exists
        # from startup — before the Station was ever opened — so a reply that
        # arrives while the window is hidden is recorded, not dropped, and a
        # reopened Station replays it. Views are dumb renderers of this.
        self.transcripts = {lid: LaneTranscript(lid)
                            for lid in ("cli", "local_llm")}
        self._transcript_lock = threading.RLock()
        self._rt_seen = set()             # lanes with at least one sample (warm/cold)

    # ------------------------------------------------------------ transcript
    def transcript(self, lane_id: str) -> LaneTranscript:
        return self.transcripts.setdefault(lane_id, LaneTranscript(lane_id))

    def transcript_lines(self, lane_id: str) -> list[str]:
        """Locked read for views (the model can be written from worker
        threads); returns the current session's rendered lines."""
        with self._transcript_lock:
            return self.transcript(lane_id).lines()

    def transcript_signature(self, lane_id: str) -> tuple:
        with self._transcript_lock:
            return self.transcript(lane_id).signature()

    def session_for(self, lane_id: str) -> str:
        """Conversation identity for transcript keys. The cli lane is its pane;
        the local lane has no pane, so it is the baker/router chat session id.
        Never "" — an empty session would let unrelated turns collide."""
        lane = self.lanes.get(lane_id)
        if lane is None:
            return f"{lane_id}:unknown"
        if lane_id == "cli":
            return lane.pane_id or f"{lane_id}:no-session"
        return lane.chat_session or lane.pane_id or f"{lane_id}:session"

    def _sync_session(self, lane_id: str) -> str:
        """Track the lane's current session and note a switch in the transcript
        (card §1: switching sessions must neither leak another session's reply
        into the new view nor suppress the new session's own turns)."""
        sid = self.session_for(lane_id)
        with self._transcript_lock:
            model = self.transcript(lane_id)
            changed = model.set_session(sid)
            if changed:
                model.note_line(sid, SYSTEM,
                                f"session {sid} selected for the "
                                f"{lane_id} head — transcript follows the session",
                                dedupe_key=f"session:{sid}")
        return sid

    def note_reply_from(self, lane_id: str, d: dict) -> bool:
        """Record one latest_reply read for a lane (safe from any thread)."""
        sid = self._sync_session(lane_id)
        with self._transcript_lock:
            changed = self.transcript(lane_id).note_reply(sid, d)
        if changed:
            self._poke_transcript_view(lane_id)
        return changed

    def note_you_said(self, lane_id: str, text: str) -> str:
        """Record the operator's words; returns the line's key so a send that
        is refused later can amend it (amend_you_said) instead of leaving a
        bubble that looks delivered."""
        sid = self._sync_session(lane_id)
        key = f"say:{time.time_ns()}"
        with self._transcript_lock:
            self.transcript(lane_id).note_line(sid, YOU, text, dedupe_key=key)
        self._poke_transcript_view(lane_id)
        return key

    def amend_you_said(self, lane_id: str, key: str, text: str):
        if not key:
            return
        sid = self._sync_session(lane_id)
        with self._transcript_lock:
            self.transcript(lane_id).note_line(sid, YOU, text, dedupe_key=key)
        self._poke_transcript_view(lane_id)

    def note_spoken(self, lane_id: str, text: str):
        sid = self._sync_session(lane_id)
        with self._transcript_lock:
            changed = self.transcript(lane_id).note_spoken(sid, text)
        if changed:
            self._poke_transcript_view(lane_id)

    def note_station_line(self, lane_id: str, text: str, kind: str = SYSTEM):
        sid = self._sync_session(lane_id)
        with self._transcript_lock:
            self.transcript(lane_id).note_line(sid, kind, text,
                                               dedupe_key=f"{kind}:{time.time_ns()}")
        self._poke_transcript_view(lane_id)

    def note_error_line(self, lane_id: str, code: str, message: str):
        """Audio/session failures must be READABLE in the Station, not just a
        red round button (card §2: never label dead input as listening)."""
        sid = self._sync_session(lane_id)
        text = f"{code}: {message}" if code else str(message)
        with self._transcript_lock:
            self.transcript(lane_id).note_line(sid, ERROR, text,
                                               dedupe_key=f"err:{code}:{text[:80]}")
        self._poke_transcript_view(lane_id)

    def note_speech_outcome(self, lane_id: str, rec: dict, text: str):
        """One speech attempt's outcome (audio._speech_outcome). The lane keeps
        the latest for Settings/status; a failure ALSO reaches the chat as a
        readable error through the audio error path, so nothing silent is left
        without a cause. "played" is worded as the sound server's report —
        never as proof that a person heard it."""
        lane = self.lanes.get(lane_id)
        if lane is None:
            return
        lane.last_outcome = dict(rec)
        turn = rec.get("turn") or ""
        tag = f" (turn {turn[-12:]})" if turn else ""
        if rec.get("outcome") == "played":
            self.set_status(lane_id, f"🔊 {text}{tag} — sent to the speaker; say if "
                                     "you did not hear it")
        elif rec.get("outcome") == "cancelled":
            self.set_status(lane_id, f"speech {text}")
        else:
            self.set_status(lane_id, f"🔇 {text}{tag}")

    def note_not_spoken(self, lane_id: str, turn: str, why: str):
        """A FRESH reply that was shown but deliberately not spoken (card A1:
        'not eligible' is a visible decision, distinct from an output failure).
        One line per turn; 🔊 Listen on the reply still plays it."""
        sid = self._sync_session(lane_id)
        with self._transcript_lock:
            self.transcript(lane_id).note_line(
                sid, SYSTEM, f"not spoken automatically: {why} — press 🔊 Listen on "
                             "the reply to hear it",
                dedupe_key=f"notspoken:{turn}")
        self._poke_transcript_view(lane_id)

    def composer_result(self, lane_id: str, text: str, sent: bool, why: str = "",
                        ack: str | None = None):
        """A Station/dictated message's fate for the composer box (card C): a
        refused message goes BACK into the box (never lost, never joined, never
        sent twice); a delivered one leaves it. Safe from any thread."""
        self.dispatch_ui(("composer", lane_id), self._apply_composer_result,
                         lane_id, text, sent, why, ack)

    def _apply_composer_result(self, lane_id, text, sent, why, ack=None):
        st = self.station
        panel = (getattr(st, "panels", {}) or {}).get(lane_id) if st is not None else None
        apply = getattr(panel, "composer_result", None)
        if apply is not None:
            apply(text, sent, why, ack)

    def _poke_transcript_view(self, lane_id: str):
        """Model writes happen on worker threads (reply poller, STT worker);
        the GTK TextView is only ever touched back on the main loop."""
        self.dispatch_ui(("transcript", lane_id), self._apply_transcript_view,
                         lane_id)

    def dispatch_ui(self, key, callback, *args, **kwargs):
        """Run a UI callback on the controller's GTK thread.

        Worker calls with the same key collapse to the latest callback/args.
        Main-thread callers stay synchronous, which preserves GTK signal
        ordering and avoids scheduling an idle for ordinary button actions.
        """
        if threading.get_ident() == self._ui_thread_id:
            with self._ui_dispatch_lock:
                # A prior worker update may already have an idle queued. Drop
                # its payload; the queued source becomes a harmless no-op.
                self._ui_pending.pop(key, None)
            try:
                return callback(*args, **kwargs)
            except Exception:
                log.debug("UI callback failed for %r", key, exc_info=True)
                return None

        schedule = False
        with self._ui_dispatch_lock:
            self._ui_pending[key] = (callback, args, kwargs)
            if key not in self._ui_scheduled:
                self._ui_scheduled.add(key)
                schedule = True
        if schedule:
            try:
                GLib.idle_add(self._run_ui_dispatch, key)
            except Exception:
                with self._ui_dispatch_lock:
                    self._ui_pending.pop(key, None)
                    self._ui_scheduled.discard(key)
                log.debug("could not enqueue UI callback for %r", key,
                          exc_info=True)
        return None

    def _run_ui_dispatch(self, key):
        with self._ui_dispatch_lock:
            payload = self._ui_pending.pop(key, None)
            self._ui_scheduled.discard(key)
        if payload is None:
            return False
        callback, args, kwargs = payload
        try:
            callback(*args, **kwargs)
        except Exception:
            log.debug("UI callback failed for %r", key, exc_info=True)
        return False

    def _apply_transcript_view(self, lane_id: str):
        st = self.station
        if st is not None:
            st.on_transcript_changed(lane_id)

    def head_views(self, lane_id: str = "") -> list:
        """Every live head view (floater or in-Station head), optionally for one
        lane. Hidden views are included; they ignore paint while unmapped."""
        views = []
        for d in (self.overlays, getattr(self, "station_heads", {})):
            for lid, v in list(d.items()):
                if not lane_id or lid == lane_id:
                    views.append(v)
        return views

    def paint_mouth(self, lane_id: str, value: float):
        """Mouth envelope -> whichever head views exist for this lane (GTK queue)."""
        for i, view in enumerate(self.head_views(lane_id)):
            self.dispatch_ui(("mouth", lane_id, i), view.set_mouth, value)

    def _refresh_views_now(self):
        for lid, overlay in (list(self.overlays.items())
                             + list(getattr(self, "station_heads", {}).items())):
            lane = self.lanes[lid]
            overlay.set_phase(lane.phase())
            overlay.update_state()
        if self.station is not None:
            try:
                self.station.on_lane_state()
            except Exception:
                log.debug("Station lane refresh failed", exc_info=True)
        if self._on_lane_state:
            try:
                self._on_lane_state()
            except Exception:
                log.debug("lane state callback failed", exc_info=True)

    # ------------------------------------------------------------------- feed
    def start_feed(self):
        self._thread = threading.Thread(target=self._feed_loop, daemon=True,
                                        name="deskthead-feed")
        self._thread.start()

    def stop_feed(self):
        self._stop.set()

    def _feed_loop(self):
        base = self.cfg["observatory_base"].rstrip("/")
        side = self.cfg["sidecar_base"].rstrip("/")
        while not self._stop.is_set():
            heads = terms = None
            tts = {}
            observatory_ok = False
            sidecar_ok = False
            try:
                heads = _get_json(base + ASSIGNMENTS)
                terms = _get_json(base + SESSIONS)
                observatory_ok = True
            except Exception as e:
                log.debug("Observatory feed error: %s", e)
            try:
                tts = _get_json(f"{side}/tts_health", timeout=3.0)
                sidecar_ok = bool(tts.get("ok"))
            except Exception as e:
                log.debug("voice sidecar health error: %s", e)
            self.services_ok = {"observatory": observatory_ok,
                                "sidecar": sidecar_ok}
            if observatory_ok:
                # A sidecar outage changes voice readiness only. Keep refreshing
                # healthy head/session state while retaining the last known TTS
                # engine and voice assignments until health returns.
                self.dispatch_ui("feed", self._apply_feed, heads, terms,
                                 tts if sidecar_ok else {})
            else:
                self.dispatch_ui("service-state", self._apply_service_states)
            time.sleep(2.5)
        return False

    def _apply_service_states(self):
        for overlay in list(self.overlays.values()):
            overlay.update_state()
        return False

    # ------------------------------------------------------- epoch plumbing
    def epoch(self, lane_id: str) -> int:
        return self._epoch[lane_id]

    def bump_epoch(self, lane_id: str, reason: str = "") -> int:
        """Supersede everything pending for THIS lane only (never the other
        lane): in-flight send bindings, transcript routing, queued speech."""
        self._epoch[lane_id] += 1
        if reason:
            log.info("[%s] epoch bumped: %s", lane_id, reason)
        return self._epoch[lane_id]

    def invalidate_lane(self, lane_id: str, reason: str = "") -> int:
        """Invalidate pending send/reply work for one lane, keeping its
        transcript history intact. Mute, hide and session changes all use this
        single cancellation boundary.
        """
        epoch = self.bump_epoch(lane_id, reason)
        if self.flow is not None:
            try:
                self.flow.invalidate_pending(lane_id, reason)
            except Exception:
                log.debug("pending voice invalidation failed for %s", lane_id,
                          exc_info=True)
        return epoch

    def capture_clip_tag(self, lane_id: str) -> dict:
        lane = self.lanes[lane_id]
        return {"lane": lane_id, "pane_id": lane.pane_id,
                "t": time.time(),
                "vad_ms": int(self.speech_pref("silence_ms"))}

    # ------------------------------------------------------- speech settings
    def speech_pref(self, name: str):
        """One canonical speech setting (tts_engine | stt_engine | silence_ms).

        The Observatory's operator settings are the ONLY authority. The app's own
        config.json values are legacy migration input (the Observatory imports them once);
        they are read here only as the bootstrap value before the first canonical answer —
        a window in which no reply can arrive, because replies come through that same
        Observatory."""
        vs = getattr(self, "voice_settings", None) or {}
        if name in vs:
            return vs[name]
        try:
            audio = self.cfg["audio"] or {}
        except (KeyError, TypeError):
            audio = {}
        value = audio.get(name)
        if value in (None, "") and name != "stt_engine":
            return SPEECH_DEFAULTS[name]
        return value if value is not None else SPEECH_DEFAULTS[name]

    def selected_tts_engine(self) -> str:
        engine = str(self.speech_pref("tts_engine") or "kokoro").lower()
        return engine if engine in ("kokoro", "chatterbox") else "kokoro"

    def speech_identity(self, lane_id: str) -> dict:
        """The selected engine AND this lane's head's voice for it, resolved together for
        ONE new speech request. Kokoro: the head's Kokoro voice, else Kokoro's concrete
        default. Chatterbox: the head's assigned clone — no clone is an explicit setup
        problem, never another engine's voice or a made-up default."""
        lane = self.lanes[lane_id]
        engine = self.selected_tts_engine()
        voices = dict(getattr(lane, "voices", None) or {})
        voice = str(voices.get(engine) or "")
        problem = ""
        if not voice and engine == "kokoro":
            voice = self.sidecar_voice_id("kokoro")
            if not voice:
                problem = "Kokoro's default voice is unknown — is the voice sidecar running?"
        elif not voice:
            problem = (f"{lane.head_name or 'this head'} has no Chatterbox voice — assign "
                       "one on the HGC Gallery page, or choose Kokoro in Settings")
        return {"engine": engine, "voice": voice, "head_slug": lane.head_slug,
                "head_name": lane.head_name, "problem": problem}

    def _apply_voice_settings(self, vs) -> bool:
        """Adopt the canonical speech settings from one feed poll. True when the selected
        engine changed (held speech made under the old identity must not replay)."""
        if not isinstance(vs, dict) or not vs.get("ok"):
            return False
        before = self.selected_tts_engine() if getattr(self, "voice_settings", None) else None
        self.voice_settings = {k: vs[k] for k in SPEECH_DEFAULTS if k in vs}
        self.voice_settings["revision"] = vs.get("revision", 0)
        self.voice_settings["conflicts"] = list(vs.get("conflicts") or [])
        return before is not None and before != self.selected_tts_engine()

    def save_speech_settings(self, updates: dict, on_done=None):
        """Write speech settings through the Observatory (the one authority) off the GTK
        thread. on_done(ok, error) runs on the GTK thread; a failed write changes nothing."""
        body = json.dumps(dict(updates)).encode()
        base = self.cfg["observatory_base"].rstrip("/")

        def work():
            ok, err = False, ""
            try:
                req = urllib.request.Request(base + VOICE_SETTINGS, data=body, method="POST",
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=5) as r:
                    d = json.loads(r.read().decode("utf-8") or "{}")
                ok = bool(d.get("ok"))
                if ok:
                    self.dispatch_ui(("speech-settings", id(body)),
                                     self._adopt_saved_speech, d)
                else:
                    err = str(d.get("error") or "save refused")
            except urllib.error.HTTPError as e:
                try:
                    err = str(json.loads(e.read().decode() or "{}").get("error") or e)
                except Exception:
                    err = str(e)
            except Exception as e:
                err = f"the Observatory is not reachable ({e})"
            if on_done:
                self.dispatch_ui(("speech-settings-done", id(body)), on_done, ok, err)
        threading.Thread(target=work, daemon=True, name="speech-settings").start()

    def _adopt_saved_speech(self, vs):
        if self._apply_voice_settings(vs):
            self._on_engine_changed()
        self._resolve_lane_voices()
        self.refresh_views()
        return False

    def _resolve_lane_voices(self):
        engine = self.selected_tts_engine()
        for lane in self.lanes.values():
            lane.voice = str((getattr(lane, "voices", None) or {}).get(engine) or "")

    def _on_engine_changed(self):
        """A held reply (output was missing) was made for the old engine: drop it rather
        than replay it under a newly selected identity. Playing speech is untouched."""
        drop = getattr(self.audio, "drop_held_speech", None) if self.audio else None
        if drop:
            for lid in list(self.lanes):
                drop(lid, f"voice engine changed to {self.selected_tts_engine()}")

    def is_muted(self) -> bool:
        return bool(self.cfg["audio"].get("mute_all"))

    def voice_state_now(self, lane_id: str) -> str:
        return self.lanes[lane_id].voice_state

    def lane_busy(self, lane_id: str) -> bool:
        return self.lanes[lane_id].phase() in ("working", "thinking", "talking")

    def set_status(self, lane_id: str, text: str):
        self.lanes[lane_id].status = text
        if text:
            log.info("[%s] status: %s", lane_id, text)
        self.refresh_views()

    def note_sent(self, lane_id: str, pane_id: str, text: str, captured_at: float):
        self.lanes[lane_id].last_send = {"pane_id": pane_id, "text": text,
                                         "captured_at": captured_at}

    # ---------------------------------------------------------------- timing
    def note_event(self, name: str, lane: str = "", rt_id: str = "", **fields):
        """One timestamped round-trip event (see heads/timing.py)."""
        try:
            return self.journal.event(name, lane=lane, rt_id=rt_id, **fields)
        except Exception:
            log.debug("timing event %s failed", name, exc_info=True)
            return ""

    def open_round_trip(self, lane_id: str, rt_id: str = "",
                        condition: str = "") -> str:
        """Start a timing record AND stamp the settings that produced it, so a
        latency number can never be read without its conditions (AU round #1:
        the raw journal had no voice/device/threshold context)."""
        try:
            rid = self.journal.open_rt(lane_id, rt_id)
            first = lane_id not in self._rt_seen
            self._rt_seen.add(lane_id)
            self.journal.set_context(rid, **(self.round_trip_context(lane_id) | {
                "condition": condition or ("cold-start" if first else "warm")}))
            return rid
        except Exception:
            return ""

    def round_trip_context(self, lane_id: str) -> dict:
        lane = self.lanes.get(lane_id)
        a = self.audio
        truth = {}
        try:
            truth = a.input_truth() if a else {}
        except Exception:
            truth = {}
        eng = self.selected_tts_engine()
        ident = self.speech_identity(lane_id) if lane else {"voice": ""}
        voice_id = ident["voice"] if lane else self.sidecar_voice_id(eng)
        voice_label = (((lane.voices or {}).get(eng) if lane else "")
                       or (self.sidecar_voice(eng) if eng == "kokoro" else "")
                       or ident.get("problem") or "")
        return {
            "head": lane.head_name if lane else "",
            "head_slug": lane.head_slug if lane else "",
            "voice_out": eng,
            # the EXACT voice, never a placeholder: the head's own pick when the
            # gallery assigned one, otherwise the sidecar's active default
            "voice_id": voice_id,
            "voice_label": voice_label,
            "voice_in": (self.speech_pref("stt_engine") or "parakeet (server default)"),
            "input_device": truth.get("device", ""),
            "input_label": truth.get("label", ""),
            "input_state": truth.get("state", ""),
            "input_is_test": bool(truth.get("test_input")),
            "output_device": ((a._output_device() if a else "")
                              or self.devices_hint("default_sink")),
            "silence_threshold_ms": int(self.speech_pref("silence_ms")),
            "vad_on_rms": float(self.cfg["audio"].get("vad_on_rms", 0.020)),
            "mute_all": bool(self.cfg["audio"].get("mute_all")),
            "second_head_visible": bool(self.cfg.lane("local_llm").get("visible")),
            "clock": "wall=CLOCK_REALTIME, mono=CLOCK_MONOTONIC, one process/host",
        }

    def sidecar_voice_id(self, engine: str = "") -> str:
        """Resolve the concrete default voice for one engine, never its UI label."""
        if not hasattr(self, "_sidecar_voice_cache"):
            self._sidecar_voice_cache = {}
        key = (engine or "kokoro").lower()
        if key in self._sidecar_voice_cache:
            return self._sidecar_voice_cache[key]
        voice = ""
        try:
            base = self.cfg["sidecar_base"].rstrip("/")
            with urllib.request.urlopen(base + "/tts_catalog", timeout=3) as r:
                d = json.loads(r.read().decode() or "{}")
            voice = str((((d.get("engines") or {}).get(key) or {}).get("default")) or "")
        except Exception:
            pass
        if not voice:
            # Health reports the actual active engine's voice. Use it only
            # when it belongs to the same engine requested; otherwise keep
            # identity unknown and retry on a later recovery/round trip.
            try:
                base = self.cfg["sidecar_base"].rstrip("/")
                with urllib.request.urlopen(base + "/tts_health", timeout=3) as r:
                    d = json.loads(r.read().decode() or "{}")
                if str(d.get("engine") or "").lower() == key:
                    voice = str(d.get("voice") or "")
            except Exception:
                pass
        if voice:
            self._sidecar_voice_cache[key] = voice
        return voice

    def sidecar_voice(self, engine: str = "") -> str:
        """Human-readable label for the resolved default voice."""
        key = (engine or "kokoro").lower()
        voice = self.sidecar_voice_id(key)
        return (f"{voice} (sidecar default for {key})" if voice
                else "sidecar default (unknown)")

    def devices_hint(self, key: str) -> str:
        try:
            return str((self.audio.devices or {}).get(key, "")) if self.audio else ""
        except Exception:
            return ""

    def note_context(self, lane_id: str, **fields):
        """Add/patch context on the lane's open round trip (e.g. the local
        head's backend+model once the answer is known)."""
        try:
            rid = self.journal.current_rt(lane_id)
            if rid:
                self.journal.set_context(rid, **fields)
        except Exception:
            pass

    def current_rt(self, lane_id: str) -> str:
        try:
            return self.journal.current_rt(lane_id)
        except Exception:
            return ""

    def mark_latency(self, key: str, val):
        """LEGACY marker name kept for the audio path: records it as a field on
        the lane's open round trip instead of a shared dict, so a metric can
        never be quoted without its endpoints."""
        try:
            rid = self.journal.current_rt(self.last_lane_touched or "cli")
            self.journal.event(f"marker:{key}", rt_id=rid or "",
                               lane=self.last_lane_touched or "cli",
                               value=val if not isinstance(val, float) else round(val, 4))
        except Exception:
            log.debug("latency marker %s failed", key, exc_info=True)

    def latency_snapshot(self, lane_id: str = "") -> dict:
        try:
            return self.journal.latest(lane_id or self.last_lane_touched or "")
        except Exception:
            return {}

    def timing_summary(self, lane_id: str = "", last: int = 0) -> dict:
        try:
            rows = self.journal.snapshot(lane=lane_id, last=last)
            from .timing import TimingJournal as TJ
            return {"samples": rows, "stats": TJ.summarise(rows)}
        except Exception:
            return {"samples": [], "stats": {}}

    def lane_gen_seconds(self, lane_id: str) -> float:
        return 8.0 if lane_id == "cli" else 15.0

    def lane_engine(self, lane_id: str) -> str:
        return self.lanes[lane_id].engine or ""

    def set_lane_engine(self, lane_id: str, engine: str):
        if engine:
            self.lanes[lane_id].engine = engine

    def set_lane_pane(self, lane_id: str, pane_id: str):
        lane = self.lanes[lane_id]
        if lane.pane_id != pane_id:
            lane.pane_id = pane_id
            lane.unavailable_pane = ""
            # nothing said about the previous session's turns may linger
            lane.status = f"talking to session {pane_id}" if pane_id else ""
            self._sync_session(lane_id)     # transcript follows the session
            self.invalidate_lane(lane_id, "pane switched")
            if self.audio:
                cancel_capture = getattr(self.audio, "cancel_lane_capture", None)
                if cancel_capture:
                    cancel_capture(lane_id, "pane switched")
                self.audio.cancel_speak(lane_id, "pane switched")
            self.dispatch_ui(("ptt-release", lane_id),
                             self._clear_ptt_hold, lane_id)
            self.refresh_views()

    def _clear_ptt_hold(self, lane_id: str):
        for overlay in self.head_views(lane_id):
            clear = getattr(overlay, "clear_ptt_hold", None)
            if clear:
                clear()

    def set_lane_session(self, lane_id: str, session_id: str):
        """Conversation identity for a pane-less lane (the local head keeps its
        own chat session id from the backend that answered)."""
        lane = self.lanes.get(lane_id)
        if lane is not None and session_id and not lane.chat_session:
            # first binding of a fresh lane: nothing to supersede, so no
            # invalidation and no cancelled capture/speech (an open channel on
            # the local head must survive its own first turn)
            lane.chat_session = session_id
            self._sync_session(lane_id)
            self.refresh_views()
            return
        if lane is not None and session_id and lane.chat_session != session_id:
            self.invalidate_lane(lane_id, "local session switched")
            if self.audio:
                cancel_capture = getattr(self.audio, "cancel_lane_capture", None)
                if cancel_capture:
                    cancel_capture(lane_id, "local session switched")
                self.audio.cancel_speak(lane_id, "local session switched")
            if self.flow is not None:
                changed = getattr(self.flow, "local_session_changed", None)
                if changed:
                    changed(lane_id)
            lane.chat_session = session_id
            self._sync_session(lane_id)
            self.dispatch_ui(("ptt-release", lane_id),
                             self._clear_ptt_hold, lane_id)
            self.refresh_views()

    def _apply_feed(self, heads: dict, terms: dict, tts: dict):
        try:
            assignments = heads.get("assignments") or {}
            if tts.get("ok"):
                # the sidecar's implicit default — reported, never used as the choice
                self.tts_active_engine = (tts.get("engine") or "").lower()
            engine_changed = self._apply_voice_settings(heads.get("voice_settings"))
            engine = self.selected_tts_engine()
            head_by_slug = {h.get("slug"): h for h in heads.get("heads") or []}
            lanes_spec = {"cli": assignments.get("cli"),
                          "local_llm": assignments.get("local_llm")}
            pane_for = self._lane_panes(terms)
            for lid, slug in lanes_spec.items():
                lane = self.lanes[lid]
                if slug and slug in head_by_slug:
                    if lane.head_slug and lane.head_slug != slug and self.audio:
                        drop = getattr(self.audio, "drop_held_speech", None)
                        if drop:
                            drop(lid, f"head changed to {slug}")
                    lane.head_slug = slug
                    h = head_by_slug[slug]
                    lane.head_name = h.get("name") or slug
                    voices = h.get("voices") or {}
                    lane.voices = dict(voices) if isinstance(voices, dict) else {}
                    lane.voice = str(lane.voices.get(engine) or "")
                pane = pane_for.get(lid)
                if pane:
                    new_pane = pane.get("pane_id", lane.pane_id)
                    if new_pane != lane.pane_id:
                        self.set_lane_pane(lid, new_pane)
                    lane.pane_title = pane.get("title", "") or pane.get("command", "")
                    lane.agent_phase = pane.get("visual_state") or "idle"
                    if lane.unavailable_pane:
                        lane.unavailable_pane = ""
                        self.set_status(lid, "selected session is available")
                else:
                    selected = lane.pane_id or self.cfg.lane(lid).get("pane_id") or ""
                    lane.agent_phase = "idle"
                    if selected:
                        msg = (f"selected session {selected} is unavailable — "
                               "voice stays on that session")
                        # once per outage: the status line is shared with the
                        # transcript view ("— no transcript for this agent —"),
                        # so comparing it re-cancelled the mic every feed tick
                        if lane.unavailable_pane != selected:
                            lane.unavailable_pane = selected
                            self.invalidate_lane(lid, "selected pane unavailable")
                            if self.audio:
                                cancel_capture = getattr(self.audio,
                                                         "cancel_lane_capture", None)
                                if cancel_capture:
                                    cancel_capture(lid, "selected pane unavailable")
                                self.audio.cancel_speak(lid, "selected pane unavailable")
                            self.dispatch_ui(("ptt-release", lid),
                                             self._clear_ptt_hold, lid)
                            self.set_status(lid, msg)
            if engine_changed:
                self._on_engine_changed()
            # head swap / first assignment -> load the avatar document
            for overlay in self.head_views():
                overlay.sync_avatar()
            self.refresh_views()
        except Exception:
            log.exception("apply_feed failed")
        return False

    def _lane_panes(self, terms: dict) -> dict:
        """Resolve lane -> pane. Priority: config-pinned pane id (dedicated test
        panes / deliberate selection) > talk_kind-tagged panes > the single most
        recently active live coding-agent terminal for the cli lane (the local
        lane NEVER guesses a coding-agent pane)."""
        out = {}
        panes = terms.get("terminals") or []
        live = [p for p in panes if not p.get("dead")]
        # A saved/operator selection is authoritative even while unavailable.
        # Never silently retarget its voice input to a different recent pane.
        pinned_by_lane = {}
        for lid in ("cli", "local_llm"):
            pinned = (self.lanes[lid].pane_id
                      or self.cfg.lane(lid).get("pane_id") or "")
            pinned_by_lane[lid] = pinned
            if pinned:
                m = next((p for p in live if p.get("pane_id") == pinned), None)
                if m:
                    out[lid] = m
        talk = {}
        for p in live:
            k = (p.get("talk_kind") or "").strip().lower()
            if k in ("cli", "agent"):
                talk.setdefault("cli", p)
            elif k in ("local_llm", "local", "baker"):
                talk.setdefault("local_llm", p)
        for lid in ("cli", "local_llm"):
            if pinned_by_lane[lid]:
                continue
            if lid in talk:
                out[lid] = talk[lid]
        if "cli" not in out and not pinned_by_lane["cli"]:
            cand = [p for p in live if p.get("command") in ("codex", "hermes", "claude")]
            if cand:
                cand.sort(key=lambda p: p.get("last_activity") or 0, reverse=True)
                out["cli"] = cand[0]
        return out

    # ------------------------------------------------------------------ views
    def attach_overlay(self, lane_id: str, overlay):
        self.overlays[lane_id] = overlay
        self.refresh_views()

    def detach_overlay(self, lane_id: str):
        self.overlays.pop(lane_id, None)

    def refresh_views(self):
        self.dispatch_ui("lane-views", self._refresh_views_now)

    # ------------------------------------------------------------- accessors
    def head_slug(self, lane_id):
        return self.lanes[lane_id].head_slug

    def head_name(self, lane_id):
        return self.lanes[lane_id].head_name

    def current_phase(self, lane_id):
        return self.lanes[lane_id].phase()

    def voice_state(self, lane_id):
        lane = self.lanes[lane_id]
        if self.cfg["audio"].get("mute_all"):
            return "muted"
        return lane.voice_state

    def set_voice_state(self, lane_id: str, state: str):
        self.lanes[lane_id].voice_state = state
        self.refresh_views()

    def set_agent_talking(self, lane_id: str, on: bool):
        self.lanes[lane_id].voice_phase = "talking" if on else ""
        self.refresh_views()

    # ---------------------------------------------------------------- actions
    def _lane_visible(self, lane_id: str) -> bool:
        get_lane = getattr(self.cfg, "lane", None)
        if get_lane is None:
            return True
        return bool(get_lane(lane_id).get("visible", True))

    def note_lane_touched(self, lane_id: str):
        self.last_lane_touched = lane_id

    def ptt_down(self, lane_id: str, origin: str = "button"):
        self.last_lane_touched = lane_id
        if not self._lane_visible(lane_id):
            self.set_status(lane_id, "push-to-talk refused — this head is hidden")
            self.set_voice_state(lane_id, "idle")
            return
        if not self.audio:
            self.set_voice_state(lane_id, "recording")   # visual feedback w/o engine yet
            return
        self.audio.ptt_down(lane_id, origin=origin)

    def ptt_up(self, lane_id: str):
        if not self.audio:
            self.set_voice_state(lane_id, "idle")
            return
        self.audio.ptt_up(lane_id)

    def channel_clicked(self, lane_id: str):
        self.last_lane_touched = lane_id
        lane = self.lanes[lane_id]
        if not self._lane_visible(lane_id):
            lane.channel_on = False
            self.set_voice_state(lane_id, "idle")
            self.set_status(lane_id, "voice channel refused — this head is hidden")
            return
        if not self.audio:
            # NO engine => NO capture. Flipping the flag here used to paint the
            # button as "listening" and leave an open-looking channel that could
            # never hear anything (and could not be switched off honestly).
            lane.channel_on = False
            self.set_voice_state(lane_id, "error")
            self.set_status(lane_id, "voice engine is not running — the channel "
                                    "did not open (heads are visuals only)")
            return
        self.audio.toggle_channel(lane_id)

    def channel_visual(self, lane_id: str):
        """(is_on, state) — the ONE truth the floater's 🎧 button renders from.

        'on' comes from the engine's own channel flag, never from a transient
        voice_state, so a refused open (dead input, muted, the other lane holds
        capture) cannot leave the button looking engaged."""
        lane = self.lanes.get(lane_id)
        if lane is None:
            return False, "idle"
        return bool(lane.channel_on), self.voice_state(lane_id)

    def set_mute_all(self, on: bool):
        was = bool(self.cfg["audio"].get("mute_all"))
        self.cfg["audio"]["mute_all"] = bool(on)
        self.cfg.save()
        if bool(on) != was:
            for lid in self.lanes:
                self.invalidate_lane(lid, "muted" if on else "unmuted")
        if self.audio:
            self.audio.set_mute_all(bool(on), already_invalidated=(bool(on) != was))
        self.refresh_views()

    def set_head_scale(self, scale: float):
        """Settings → Heads: floating head size (50 % / default / 150 %). Only the
        floaters change; voice, sessions and the Station's locked heads do not."""
        from .overlay import head_scale
        ui = self.cfg["ui"]
        ui["head_scale"] = float(scale)
        ui["head_scale"] = head_scale(self.cfg)       # snapped to an offered size
        self.cfg.save()
        for lane_id, ov in list(self.overlays.items()):
            hidden = callable(getattr(ov, "get_visible", None)) and not ov.get_visible()
            if hidden:
                # Station mode (the only place the setting lives): rebuild the
                # hidden floater at its new size — a non-resizable GTK toplevel
                # does not reliably shrink in place (seen live on one of two
                # heads). Lanes, voice and sessions are untouched.
                self._rebuild_overlay(lane_id)
                continue
            apply = getattr(ov, "apply_scale", None)
            if callable(apply):
                apply()
        return ui["head_scale"]

    def _rebuild_overlay(self, lane_id: str):
        from .overlay import HeadOverlay
        old = self.overlays.get(lane_id)
        if old is not None:
            old.shutdown()
        self.attach_overlay(lane_id, HeadOverlay(lane_id, self, self.cfg))
        if old is not None:
            old.destroy()

    def set_lane_visible(self, lane_id: str, visible: bool):
        lane_cfg = self.cfg.lane(lane_id)
        if bool(lane_cfg.get("visible")) == bool(visible):
            return
        lane_cfg["visible"] = bool(visible)
        self.cfg.save()
        if visible:
            self.show_lane(lane_id)
        else:
            self.hide_lane(lane_id)

    def show_lane(self, lane_id: str):
        """A lane became visible: give it a head in the ACTIVE presentation only."""
        if self.mode == "station":
            if self.station is not None:
                self.station.sync_heads()
            return
        if lane_id in self.overlays:
            ov = self.overlays[lane_id]
            if not ov.get_visible():
                ov.present_head()
            return
        from .overlay import HeadOverlay
        ov = HeadOverlay(lane_id, self, self.cfg)
        self.attach_overlay(lane_id, ov)
        ov.show_all()

    def hide_lane(self, lane_id: str):
        self.invalidate_lane(lane_id, "head hidden")
        ov = self.overlays.pop(lane_id, None)
        if self.audio:
            try:
                self.audio.lane_hidden(lane_id, already_invalidated=True)
            except Exception:
                log.exception("audio lane shutdown for %s", lane_id)
        if self.station is not None:
            try:
                self.station.sync_heads()
            except Exception:
                log.exception("station head removal for %s", lane_id)
        if ov is None:
            return
        ov.shutdown()
        ov.destroy()

    def visible_lanes(self) -> list:
        return [lid for lid in self.lanes if self._lane_visible(lid)]

    def close_head(self, lane_id: str):
        """The small X beside a floating head.

        One of two heads: that lane alone is cancelled (capture, pending send,
        speech) and hidden; the other head is never retargeted or touched.
        The LAST head: the whole app exits cleanly (capture/playback/hotkeys
        released) instead of leaving an invisible listening process. Its lane
        stays configured visible, so the next launch has a usable head."""
        others = [lid for lid in self.visible_lanes() if lid != lane_id]
        if not others:
            log.info("[%s] last head closed — quitting the app", lane_id)
            self.note_event("head_closed", lane=lane_id, last=True)
            self.quit()
            return
        log.info("[%s] head closed (other head %s keeps running)", lane_id, others)
        self.note_event("head_closed", lane=lane_id, last=False)
        self.set_lane_visible(lane_id, False)
        self.publish_presentation()

    # ------------------------------------------------------- presentations
    def _ensure_station(self):
        if self.station is None:
            from .station import StationWindow
            self.station = StationWindow(self, self.cfg)
        return self.station

    def _settle_view_holds(self, views):
        """A view is about to be unmapped. A pointer-held PTT keeps its ONE
        owner (the audio engine's physical-button release watch ends it exactly
        once, wherever the pointer is); the vanishing view only drops its own
        pressed/motion latch so nothing revives it later."""
        for v in views:
            clear = getattr(v, "clear_ptt_hold", None)
            if clear:
                try:
                    clear()
                except Exception:
                    log.debug("clear hold failed", exc_info=True)

    def enter_station(self, source: str = "gear", nonce: str = "") -> dict:
        """Switch THIS instance to Station mode (or raise an open Station)."""
        was = self.mode
        if was != "station":
            self._settle_view_holds(list(self.overlays.values()))
            for ov in list(self.overlays.values()):
                try:
                    ov.hide_head()
                except Exception:
                    log.exception("hiding floater failed")
            self.mode = "station"
        st = self._ensure_station()
        st.present_or_open()
        self._record_activation("station", source, nonce, was)
        self.refresh_views()
        return {"ok": True, "mode": self.mode, "was": was}

    def enter_heads(self, source: str = "back", nonce: str = "") -> dict:
        """Hide/close Station and restore the floating heads at their saved places."""
        was = self.mode
        if self.station is not None and was == "station":
            self._settle_view_holds(list(self.station_heads.values()))
            try:
                self.station.hide_station()
            except Exception:
                log.exception("hiding Station failed")
        self.mode = "heads"
        lanes = self.visible_lanes()
        if not lanes:
            # never zero recoverable controls: the primary head comes back
            self.cfg.lane("cli")["visible"] = True
            self.cfg.save()
            lanes = ["cli"]
        for lid in lanes:
            self.show_lane(lid)
        for lid, ov in list(self.overlays.items()):
            if lid not in lanes:
                continue
            if not ov.get_visible():
                ov.present_head()
        self._record_activation("heads", source, nonce, was)
        self.refresh_views()
        return {"ok": True, "mode": self.mode, "was": was}

    def open_station(self):
        """Head gear / menu: activate Station mode (not a second presentation)."""
        return self.enter_station("gear")

    def present_current(self, source: str = "launcher", nonce: str = "") -> dict:
        """A plain relaunch while running: raise what is showing, change nothing."""
        if self.mode == "station":
            return self.enter_station(source, nonce)
        return self.enter_heads(source, nonce)

    def _record_activation(self, cmd, source, nonce, was):
        self.last_activation = {"cmd": cmd, "source": source, "nonce": nonce or "",
                                "from_mode": was, "mode": self.mode,
                                "at": time.time()}
        self.note_event("presentation", mode=self.mode, source=source, was=was)
        self.publish_presentation()

    def presentation_state(self) -> dict:
        st = self.station
        st_mapped = bool(st is not None and st.get_mapped())
        st_iconified = bool(st is not None and getattr(st, "_iconified", False))
        return {
            "pid": os.getpid(),
            "mode": self.mode,
            "station_mapped": st_mapped,
            "station_iconified": st_iconified,
            "floaters_mapped": sorted(lid for lid, ov in self.overlays.items()
                                      if ov.get_mapped()),
            "station_heads": sorted(self.station_heads),
            "visible_lanes": self.visible_lanes(),
            "capture_owner": (list(self.audio.capture_owner() or [])
                              if self.audio else []),
            "activation": dict(self.last_activation),
            # where this instance really runs from (the Observatory status shows it): the
            # repo package, never an installed copy
            "package": os.path.dirname(os.path.abspath(__file__)),
            "updated_at": time.time(),
        }

    def publish_presentation(self):
        """Atomic `presentation.json` beside the instance lock: the read-only
        Observatory status reads it to say which presentation is up and to
        confirm that a specific HologramChat-tab click (nonce) activated us."""
        if self._quitting:
            return
        try:
            path = os.path.join(state_dir(), "presentation.json")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.presentation_state(), fh)
            os.replace(tmp, path)
        except Exception:
            log.debug("presentation publish failed", exc_info=True)

    def handle_ipc(self, req: dict) -> dict:
        """Validated single-instance request (ipc.validate_request) -> reply."""
        cmd, nonce, source = req["cmd"], req.get("nonce", ""), req.get("source", "ipc")
        if self._quitting:
            return {"ok": False, "error": "quitting"}
        if cmd == "status":
            return {"ok": True, **self.presentation_state()}
        if cmd == "station":
            res = self.enter_station(source, nonce)
        elif cmd == "heads":
            res = self.enter_heads(source, nonce)
        else:
            res = self.present_current(source, nonce)
        return {**res, "pid": os.getpid(), "nonce": nonce}

    def quit(self):
        """Explicit clean quit, staged so a stall is attributable to a step
        instead of looking like 'the app ignored SIGTERM' (AU round #4)."""
        import time as _t
        if self._quitting:
            return
        self._quitting = True
        t0 = _t.monotonic()
        if self.ipc is not None:
            try:
                self.ipc.stop()
            except Exception:
                log.exception("control socket stop")
        try:
            os.unlink(os.path.join(state_dir(), "presentation.json"))
        except OSError:
            pass
        log.info("quitting: stage 1 stop feed")
        try:
            self.stop_feed()
        except Exception:
            log.exception("stop_feed")
        log.info("quitting: stage 2 overlays (%.3fs)", _t.monotonic() - t0)
        for ov in list(self.overlays.values()):
            try:
                ov.shutdown()
            except Exception:
                log.exception("overlay shutdown")
        if self.audio:
            log.info("quitting: stage 3 audio (%.3fs)", _t.monotonic() - t0)
            try:
                self.audio.shutdown()
            except Exception:
                log.exception("audio shutdown")
        if self.hotkeys:
            log.info("quitting: stage 4 hotkeys (%.3fs)", _t.monotonic() - t0)
            try:
                self.hotkeys.shutdown()
            except Exception:
                log.exception("hotkey ungrab")
        from gi.repository import Gtk
        log.info("quitting: stage 5 main_quit (%.3fs)", _t.monotonic() - t0)
        Gtk.main_quit()

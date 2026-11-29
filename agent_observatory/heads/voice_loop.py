"""VoiceFlow + ReplyPoller — desktop port of /talk's send & speak policy.

One owner of transcript routing, the spoken stop-word gate, guarded sends and
the latest_reply watch loop, shared by buttons, hotkeys and typed Station
input. Rules ported 1:1 from app.js (sendToPane 6128, autoSend 6174,
baselineSession 6448, pollReply 6462, stop-gate in endListen/handleTranscript):

  * armed turns: a reply is spoken ONLY if it answers the committed send
    (ledger seq / prompt text+time / newer-turn floor), never an older turn;
  * dedupe by (hash, turn); stored replies settle on 2 equal reads, a
    provider final_answer is settled by record;
  * never START speech while this lane's mic is recording or the lane's own
    voice is speaking (the other lane is independent — §G-S4);
  * voice-off / muted / covered=false replies are CONSUMED (hash advanced)
    so they can never blurt when voice comes back;
  * cancel paths (mute, pane switch, hide, quit, new utterance) bump the lane
    epoch: a late ack must not arm, a late read must not speak.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from urllib.request import Request

from .platform import ui_dispatcher

GLib = ui_dispatcher()  # Shared reply/guard logic; native UI scheduling is per OS.

from . import backends, timing
from .session import strip_memory_citations

log = logging.getLogger("heads.voice")

STOP_SOFT = ["stop", "wait", "hold", "hold on", "hold up", "hang on", "pause",
             "whoa", "woah", "one sec", "hey stop"]
STOP_HARD = ["abort", "cancel", "kill it", "stop stop", "emergency stop",
             "enough", "knock it off", "shut it down"]
STOP_COOLDOWN_S = 1.5


def norm_stop(s: str) -> str:
    s = re.sub(r"[.,!?;:]+", " ", str(s or "").lower())
    return re.sub(r"\s+", " ", s).strip()


def match_stop(text: str):
    t = norm_stop(text)
    if not t:
        return None
    allw = ([{"p": p, "tier": "hard"} for p in STOP_HARD] +
            [{"p": p, "tier": "soft"} for p in STOP_SOFT])
    allw.sort(key=lambda x: -len(x["p"]))
    for w in allw:
        if t == w["p"] or t.startswith(w["p"] + " "):
            return {"tier": w["tier"], "phrase": w["p"]}
    return None


class ReplyPoller:
    """latest_reply watcher for ONE lane (the agent lane uses it; the baker
    lane speaks from its own chat call)."""

    def __init__(self, lane_id: str, flow: "VoiceFlow"):
        self.lane_id = lane_id
        self.flow = flow
        self.stop = threading.Event()
        self.baselined = False
        self.armed = False
        self.arm_for = None
        self.last_spoken_hash = ""
        self.last_spoken_turn = ""
        self.spoken_turn = None
        self.cancelled_turn = None
        self.last_reply_turn = ""
        self.pending_hash = ""
        self.pending_stable = 0
        self._thread: threading.Thread | None = None
        self._kick = threading.Event()
        # card A2: follow the selected conversation through ptyd's ledger
        self.ledger_pane = ""            # pane the floor belongs to
        self.ledger_floor = None         # newest ledger seq already seen (None = unread)
        self._ledger_at = 0.0
        self.unarmed_reason = ""         # why the newest fresh reply is not ours
        self._reported_mixed = set()
        # ledger seqs of the operator's own turns not yet answered: claude folds
        # turns queued mid-reply into ONE turn bound to the first of them
        self.open_seqs = set()

    # -- identity port (replyAnswersSent / sentReplyBound, app.js 5130-5166)
    @staticmethod
    def _norm_prompt(t: str) -> str:
        return re.sub(r"\s+", " ", str(t or "")).strip()

    def answers_sent(self, d: dict) -> bool:
        a = self.arm_for
        if not a:
            return True
        if d.get("unattributed") is True or (
                str(d.get("turn") or "").startswith("wavefront:")
                and d.get("attribution") != "operator"):
            # not verifiably the operator's turn (a machine or mixed goal, or provenance unknown):
            # never the reply to a send of ours, whatever its turn id or prompt text says — held
            # until the provider attributes it. A wavefront turn must be attributed POSITIVELY.
            return False
        if a.get("seq") is not None and d.get("input_seq") is not None:
            seq = int(d["input_seq"])
            return seq == int(a["seq"]) or seq in getattr(self, "open_seqs", ())
        if a.get("text") and d.get("prompt") is not None:
            if self._norm_prompt(d["prompt"]) != self._norm_prompt(a["text"]):
                return False
            at, pat = a.get("at"), d.get("prompt_at")
            return not (at is not None and pat is not None and float(pat) < float(at) - 0.05)
        return d.get("turn") is not None and str(d["turn"]) != a.get("floor")

    def _held(self, d: dict, why: str):
        """Log, once per reply and reason, why a fresh complete reply is not
        spoken yet (2026-10-25: a reply sat unspoken for 7 quiet seconds and
        the log could not say why)."""
        key = (d.get("hash") or "", d.get("turn"), why)
        if key != getattr(self, "_held_key", None):
            self._held_key = key
            log.info("[%s] reply turn=%s held: %s (armed_for=%s input_seq=%s)",
                     self.lane_id, d.get("turn"), why,
                     (self.arm_for or {}).get("seq"), d.get("input_seq"))

    def mark_spoken(self, d: dict):
        getattr(self, "open_seqs", set()).clear()
        self.last_spoken_hash = d.get("hash") or ""
        self.last_spoken_turn = str(d["turn"]) if d.get("turn") is not None else ""

    def baseline(self):
        pid = self.flow.pane_for(self.lane_id)
        d = self.flow.client.latest_reply(pid) if pid else {}
        if d and not d.get("error"):
            if self.flow.pane_for(self.lane_id) == pid:
                self.mark_spoken(d)
        self._baseline_ledger(pid)
        self.baselined = True

    # -- card A2: follow the selected conversation -------------------------
    LEDGER_EVERY_S = 0.5
    LEDGER_UNREADABLE = ("the Observatory does not offer this session's message log right "
                         "now (it may need its update/restart), so messages typed in the "
                         "terminal cannot be followed")

    def _baseline_ledger(self, pid: str):
        """Everything already in the pane's ledger is history: only turns
        typed AFTER this point can be followed (never an old turn)."""
        read = getattr(self.flow.client, "input_log", None)
        self.ledger_pane, self.ledger_floor = pid or "", None
        if not pid or read is None:
            return
        d = read(pid, after=2 ** 31 - 1)
        if isinstance(d, dict) and not d.get("error") and self.flow.pane_for(
                self.lane_id) == pid:
            self.ledger_floor = int(d.get("seq") or 0)
            if self.unarmed_reason.startswith(self.LEDGER_UNREADABLE[:24]):
                self.unarmed_reason = ""
        elif isinstance(d, dict) and d.get("error"):
            # say the real reason instead of blaming a machine prompt
            self.unarmed_reason = self.LEDGER_UNREADABLE

    def watch_ledger(self, pid: str):
        """Arm for a FRESH clean turn the operator typed into the selected
        terminal. Only ptyd's ledger decides: machine prompts never appear in
        it, a `mixed` line is explained and never followed, our own Station
        sends are armed by the send path itself."""
        flow = self.flow
        read = getattr(flow.client, "input_log", None)
        if read is None or not pid:
            return
        now = time.monotonic()
        if now - self._ledger_at < self.LEDGER_EVERY_S:
            return
        self._ledger_at = now
        if self.ledger_pane != pid or self.ledger_floor is None:
            self._baseline_ledger(pid)
            return
        d = read(pid, after=self.ledger_floor)
        if not isinstance(d, dict) or d.get("error") or flow.pane_for(self.lane_id) != pid:
            return
        floor, newest = self.ledger_floor, None
        for ev in d.get("events") or []:
            try:
                seq = int(ev.get("seq"))
            except (TypeError, ValueError):
                continue
            if seq <= floor:
                continue
            floor = seq
            if ev.get("mixed"):
                self.unarmed_reason = (f"terminal message #{seq} mixed text from "
                                       f"{', '.join(ev.get('sources') or []) or 'several writers'}"
                                       " — it is not treated as anyone's turn")
                if seq not in self._reported_mixed:
                    self._reported_mixed.add(seq)
                    flow.ctrl.note_station_line(
                        self.lane_id, f"⚠ the terminal submitted one line made of text from "
                                      f"more than one writer (#{seq}); it is not treated as "
                                      "your turn, so its reply is not spoken automatically")
                continue
            if ev.get("source") != "direct_terminal" or not str(ev.get("text") or "").strip():
                continue
            newest = dict(ev, seq=seq)
        self.ledger_floor = floor
        if newest is None:
            return
        if not flow.follow_terminal(self.lane_id):
            self.unarmed_reason = ("“speak replies to turns typed in the terminal” is off "
                                   "in Settings → Voice")
            return
        flow.follow_direct_turn(self.lane_id, pid, newest)

    def arm(self, commit):
        self.armed = True
        self.arm_for = {"seq": (commit or {}).get("seq"),
                        "text": (commit or {}).get("text", ""),
                        "at": (commit or {}).get("at"),
                        "rt_id": (commit or {}).get("rt_id"),
                        "origin": (commit or {}).get("origin", "station"),
                        "floor": self.last_reply_turn}
        self.unarmed_reason = ""
        try:
            seq = int((commit or {}).get("seq"))
            self.__dict__.setdefault("open_seqs", set()).add(seq)
            if self.ledger_floor is not None and seq > self.ledger_floor:
                self.ledger_floor = seq       # our own send is not a terminal turn
        except (TypeError, ValueError):
            pass
        self._kick.set()

    def disarm(self):
        self.armed = False
        self.arm_for = None
        self.pending_hash, self.pending_stable = "", 0

    # -- main loop (port of pollReply's body) -----------------------------
    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name=f"replypoll-{self.lane_id}")
        self._thread.start()

    def _loop(self):
        while not self.stop.is_set():
            try:
                self.poll_once()
            except Exception:
                log.exception("reply poll failed")
            waiting = (self.armed and self.flow.tts_on(self.lane_id)
                       and not self.flow.lane_speaking(self.lane_id))
            timeout = 0.2 if waiting else 1.6
            self._kick.wait(timeout)
            self._kick.clear()

    def poll_once(self):
        flow, lid = self.flow, self.lane_id
        pid = flow.pane_for(lid)
        if not pid:
            return
        if self.baselined:
            try:
                self.watch_ledger(pid)
            except Exception:
                log.debug("ledger follow failed", exc_info=True)
        epoch = flow.ctrl.epoch(lid)
        session = flow.ctrl.session_for(lid)
        arm_before_read = dict(self.arm_for) if self.arm_for else None
        d = flow.client.latest_reply(pid)
        if not d or d.get("error"):
            return
        if (flow.ctrl.epoch(lid) != epoch or flow.pane_for(lid) != pid
                or flow.ctrl.session_for(lid) != session
                or self.arm_for != arm_before_read):
            # A mute/hide/session switch/new committed send may race the HTTP
            # read. Do not route a reply across that cancellation boundary.
            return
        self.last_reply_turn = (str(d["turn"]) if d.get("turn") is not None else "")
        if d.get("covered") is False:
            flow.set_status(lid, "— no transcript for this agent —")
            self.mark_spoken(d)
            self.disarm()
            return
        flow.show_reply(lid, d)                # model first: display is not speech
        if not flow.tts_on(lid):
            # Voice off/muted: CONSUME + disarm — turning voice back on must
            # never replay someone else's reply. DISPLAY keeps it either way.
            if d.get("hash"):
                self.mark_spoken(d)
                self.cancelled_turn = (str(d["turn"]) if d.get("turn") is not None else None)
            self.disarm()
            return
        if (not d.get("text") or d.get("role") != "assistant" or not d.get("complete")):
            self.pending_hash, self.pending_stable = d.get("hash"), 0
            return
        if not self.baselined:
            return
        turn_s = str(d["turn"]) if d.get("turn") is not None else None
        if (d.get("hash") == self.last_spoken_hash
                and not (turn_s and turn_s != self.last_spoken_turn)
                and not (self.armed and turn_s and turn_s != str(self.spoken_turn)
                         and turn_s != self.cancelled_turn
                         and self.bound(d))):
            return
        if not self.armed:
            # B1: only speak replies to the operator's own turns. Card A1: a
            # FRESH reply that is not spoken says why, once per turn.
            if turn_s and turn_s != self.last_spoken_turn:
                self._held(d, "not armed: " + (self.unarmed_reason or "no own send"))
                note = getattr(flow.ctrl, "note_not_spoken", None)
                if note is not None:
                    note(lid, turn_s, self.unarmed_reason or
                         "it answers a prompt that was not typed by you in Station or "
                         "in this terminal (a machine or crew prompt, another app, or "
                         "a turn from before this session was selected)")
            self.mark_spoken(d)
            return
        if not self.answers_sent(d):
            self._held(d, f"does not answer the armed send (open seqs "
                          f"{sorted(getattr(self, 'open_seqs', ()))})")
            self.pending_hash, self.pending_stable = "", 0
            return
        if d.get("hash") == self.pending_hash:
            self.pending_stable += 1
        else:
            self.pending_hash = d.get("hash")
            self.pending_stable = 1
        settled = d.get("final") is True or self.pending_stable >= 2
        if settled and not flow.mic_listening(lid) and not flow.lane_speaking(lid):
            self.mark_spoken(d)
            self.spoken_turn = turn_s
            # CARD §4: 'final ready' = this app is holding the COMPLETE final
            # reply for the committed send. Measured here, on the poller thread,
            # not guessed later from a /speak request duration.
            flow.ctrl.note_context(
                lid, agent_backend=str(d.get("source") or ""),
                reply_source=str(d.get("reply_source") or ""),
                pane=pid, turn=str(turn_s or ""))
            flow.ctrl.note_event(
                timing.FINAL_READY, lane=lid,
                rt_id=(self.arm_for or {}).get("rt_id") or flow.ctrl.current_rt(lid),
                turn=turn_s, reply_hash=d.get("hash") or "",
                reply_source=d.get("reply_source") or "",
                source=d.get("source") or "", chars=len(d.get("text") or ""),
                final_flag=bool(d.get("final")), stable_reads=self.pending_stable,
                pane=pid)
            text = strip_memory_citations(d["text"])
            arm_at_queue = dict(self.arm_for) if self.arm_for else None
            GLib.idle_add(lambda t=text, l=lid, e=epoch, p=pid, s=session,
                          a=arm_at_queue, turn=turn_s,
                          h=str(d.get("hash") or ""):
                          flow.speak_queued_reply(l, t, e, p, s, self, a,
                                                  turn, h))
        elif settled:
            self._held(d, "the operator is speaking" if flow.mic_listening(lid)
                       else "the head is still speaking")
        # else: not consumed — spoken on a later poll

    def bound(self, d: dict) -> bool:
        a = self.arm_for
        if not a or not self.answers_sent(d):
            return False
        return (a.get("seq") is not None and d.get("input_seq") is not None) or bool(
            a.get("text") and d.get("prompt") is not None and a.get("at") is not None
            and d.get("prompt_at") is not None)


class VoiceFlow:
    def __init__(self, controller, client, audio, cfg):
        self.ctrl = controller
        self.client = client
        self.audio = audio
        self.cfg = cfg
        self._last_stop = {}
        self._send_inflight = {}
        self._baker_hist = {}
        self._baker_sid = {}
        self._local_turn = {}             # lane -> committed turn count (identity)
        self._local_active_identity = {}
        self._local_inflight = {}         # lane -> turn identity currently generating
        audio.on_transcript = self.on_transcript
        self.pollers = {lid: ReplyPoller(lid, self) for lid in ("cli",)}
        for p in self.pollers.values():
            p.start()

        def seed_baselines():
            time.sleep(3.0)           # let the feed resolve the pane id first
            for p in self.pollers.values():
                try:
                    p.baseline()
                except Exception:
                    log.exception("baseline seed failed")
        threading.Thread(target=seed_baselines, daemon=True).start()
        self._pane_seen_baseline = set()

    def invalidate_pending(self, lane_id: str, reason: str = ""):
        """Drop queued/reply-poll work for one lane without touching its
        already-recorded transcript. The old network worker may finish, but its
        token/epoch can no longer arm or speak a reply.
        """
        poller = self.pollers.get(lane_id)
        if poller:
            poller.disarm()
        self._send_inflight.pop(lane_id, None)
        if reason:
            log.info("[%s] pending voice work invalidated: %s", lane_id, reason)

    def local_session_changed(self, lane_id: str):
        """Invalidate only the local generation identity for a session switch.

        Mute and hide bump the audio epoch while preserving a committed answer;
        a real session switch makes that worker's eventual answer obsolete.
        """
        self._local_active_identity.pop(lane_id, None)
        self._local_inflight.pop(lane_id, None)

    def cancel_native_lane(self, lane_id: str, reason: str = "cancelled"):
        """Cancel native voice and local generation, independently of provider keys.

        An explicit Stop/Abort is a turn cancellation, so a late local stream
        must not repopulate the transcript or status after the operator stopped
        it. Mute/hide use ``invalidate_lane`` directly and intentionally retain
        a committed final in history while cancelling only its audio.
        """
        self.ctrl.invalidate_lane(lane_id, reason)
        self.local_session_changed(lane_id)
        if self.audio:
            cancel_capture = getattr(self.audio, "cancel_lane_capture", None)
            if cancel_capture:
                cancel_capture(lane_id, reason)
            self.audio.cancel_speak(lane_id, reason)

    # ------------------------------------------------------------ helpers
    def pane_for(self, lane_id: str) -> str:
        return self.ctrl.lanes[lane_id].pane_id or ""

    def set_status(self, lane_id: str, text: str):
        self.ctrl.set_status(lane_id, text)

    def tts_on(self, lane_id: str) -> bool:
        lane = self.ctrl.lanes[lane_id]
        if self.ctrl.is_muted():
            return False
        if not self.ctrl.cfg.lane(lane_id).get("visible"):
            return False
        if lane_id == "cli":
            return bool(lane.pane_id)
        return True

    def lane_speaking(self, lane_id: str) -> bool:
        return lane_id in self.audio._speaking and \
            not self.audio._speaking[lane_id]["cancel"].is_set()

    def mic_listening(self, lane_id: str) -> bool:
        # hold speech only while the operator's OWN clip is being captured
        return self.audio.segment_active(lane_id)

    def show_reply(self, lane_id: str, d: dict):
        """Record into the shared transcript MODEL (exists whether or not the
        Station window was ever opened — card §1)."""
        try:
            self.ctrl.note_reply_from(lane_id, d)
        except Exception:
            log.debug("transcript record failed", exc_info=True)

    # ------------------------------------------- follow the conversation (A2)
    def follow_terminal(self, lane_id: str) -> bool:
        """Speak replies to turns the operator types straight into the selected
        terminal (Settings → Voice; on by default)."""
        return lane_id == "cli" and bool(self.cfg["audio"].get("follow_terminal", True))

    def follow_direct_turn(self, lane_id: str, pid: str, ev: dict):
        """A fresh, clean turn typed in the selected terminal (ptyd ledger).

        It supersedes older pending voice work on this lane — rapid successive
        turns cancel the superseded audio, history stays — and arms the poller
        for exactly that ledger seq, so only ITS completed reply is spoken,
        once. The chat shows the operator's words as typed in the terminal;
        nothing is written to the ledger or the stored chat."""
        if self.pane_for(lane_id) != pid:
            return
        seq = ev.get("seq")
        self.ctrl.invalidate_lane(lane_id, "new terminal turn")
        self.audio.cancel_speak(lane_id, "new terminal turn")
        rt_id = self.ctrl.open_round_trip(lane_id, condition="terminal-turn")
        self.ctrl.note_event(timing.SENT, lane=lane_id, rt_id=rt_id, ok=True, pane=pid,
                             seq=seq, turn=seq, via="direct_terminal",
                             ledger_at=ev.get("at"))
        text = str(ev.get("text") or "")
        self.ctrl.note_you_said(lane_id, f"{text}  ⌨ typed in the terminal")
        poller = self.pollers.get(lane_id)
        if poller is not None:
            poller.arm({"seq": seq, "text": text, "at": ev.get("at"), "rt_id": rt_id,
                        "origin": "direct_terminal"})
        self.set_status(lane_id, f"following your terminal message #{seq} — its reply "
                                 "will be spoken")

    # ---------------------------------------------------- echo control (D)
    ECHO_AFTER_S = 1.5
    _WORD_RE = re.compile(r"[a-z0-9']+")

    def is_own_echo(self, lane_id: str, text: str, clip_tag) -> bool:
        """True when a transcript is the head's OWN voice coming back through
        the microphone: captured while (or just after) it spoke, and made of
        the words it was saying. The level gate in audio._barge_gate keeps
        most echo out; this is the text-level backstop so it is never SENT."""
        ctx = {}
        try:
            ctx = self.audio.spoken_echo_context(lane_id)
        except Exception:
            ctx = {}
        spoken = str(ctx.get("text") or "").lower()
        if not spoken:
            return False
        tag = clip_tag or {}
        during = bool(tag.get("during_speech"))
        end, seg = ctx.get("end"), tag.get("segment_started")
        if not during and end is not None and seg is not None:
            during = float(seg) <= float(end) + self.ECHO_AFTER_S
        if not during:
            return False
        words = self._WORD_RE.findall(str(text or "").lower())
        if not words:
            return False
        vocab = set(self._WORD_RE.findall(spoken))
        hits = sum(1 for w in words if w in vocab)
        return hits / len(words) >= (1.0 if len(words) == 1 else 0.6)

    # --------------------------------------------------------- transcripts
    def on_transcript(self, lane_id: str, text: str, meta: dict, clip_tag):
        log.info("[%s] transcript %r (stt engine=%s)", lane_id, text[:120],
                 meta.get("engine"))
        stop = match_stop(text)
        if not stop and self.is_own_echo(lane_id, text, clip_tag):
            log.info("[%s] transcript dropped as the head's own voice: %r", lane_id,
                     text[:80])
            self.ctrl.note_event("echo_rejected", lane=lane_id, chars=len(text))
            self.set_status(lane_id, "ignored: the microphone heard the head's own voice "
                                     "— nothing was sent")
            lane = self.ctrl.lanes[lane_id]
            self.audio._set_state(lane_id, "listening" if lane.channel_on else "idle")
            return
        now = time.monotonic()
        proc = (self.ctrl.lane_busy(lane_id)
                or any(p.armed for p in self.pollers.values())
                or bool(self._send_inflight.get(lane_id))
                or bool(self._local_inflight.get(lane_id))
                or lane_id in getattr(self.audio, "_speaking", {}))
        if stop and proc and now - self._last_stop.get(lane_id, 0.0) > STOP_COOLDOWN_S:
            self._last_stop[lane_id] = now
            self.cancel_native_lane(lane_id, f"stop-word {stop['tier']}")
            if lane_id in self.pollers:
                self.pollers[lane_id].disarm()
            if lane_id == "local_llm":
                self.set_status(lane_id, f"🛑 {stop['tier']} stop — local generation/speech cancelled")
                return
            pid = (clip_tag or {}).get("pane_id") or self.pane_for(lane_id)
            if not pid:
                self.set_status(lane_id, f"🛑 {stop['tier']} stop — local speech cancelled; no session key sent")
                return
            # Never answer a Hermes approval even with a stop word (app.js
            # 6303-6305): Esc/ctrl+c WOULD be an answer to the panel.
            try:
                pane = self.client.pane_state(pid) or {}
            except Exception as e:
                self.set_status(lane_id, f"speech cancelled locally; pane state unavailable: {e}")
                return
            if pane.get("hermes_approval") and not pane.get("dead"):
                self.set_status(lane_id, "⚠ approval pending in the pane — local speech cancelled; "
                                         "no provider key sent (answer it yourself)")
                return
            res = self.client.stop_pane(pid, hard=(stop["tier"] == "hard"))
            if not res.delivered:
                # server re-check: not PROCESSING anymore -> honest no-op, no cancel noise
                self.set_status(lane_id, f"speech cancelled locally; provider stop not sent "
                                         f"({res.error or 'pane idle'})")
                return
            if res.ok:
                self.set_status(lane_id,
                                f"🛑 {stop['tier']} stop “{stop['phrase']}” sent")
            else:
                self.set_status(lane_id,
                                f"stop-word blocked: {res.error or 'pane not ready'}")
                self.audio._err(lane_id, "stop-failed", res.error or "keys refused")
            return
        self.transcribe_to(lane_id, text, clip_tag)

    def transcribe_to(self, lane_id: str, text: str, clip_tag=None):
        """Route an utterance to its lane's writer. The clip's routing was
        captured at record time (clip_tag): a lane/pane switch while it was
        transcribing cannot retarget it."""
        text = strip_memory_citations(text).strip()
        images = list((clip_tag or {}).get("attachment_ids") or [])
        if not text and not images:
            return
        if images and lane_id != "cli":
            # images reach a coding-agent PANE only; the local model has no image door
            self.set_status(lane_id, "images can only be sent to a coding-agent session")
            return
        if lane_id != "cli":
            # bind the local chat identity BEFORE recording the question, so the
            # first exchange shows question + reply in the same session view
            sid = self._baker_sid.get(lane_id) or f"local:{uuid.uuid4().hex[:10]}"
            self._baker_sid[lane_id] = sid
            self.ctrl.set_lane_session(lane_id, sid)
        n = len(images)
        shown = text if not n else (f"🖼 {n} image{'s' if n != 1 else ''}"
                                    + (f" · {text}" if text else " (image only)"))
        said = self.ctrl.note_you_said(lane_id, shown)
        if lane_id == "cli":
            clip_tag = dict(clip_tag or {}, said_key=said if isinstance(said, str) else "")
            self._send_cli(lane_id, text, clip_tag)
        else:
            self._send_local_llm(lane_id, text, clip_tag)

    def typed_send(self, lane_id: str, text: str, composer_ack: str | None = None,
                   attachment_ids: list | None = None):
        """Station text input: the SAME path — typed text can never skip a
        guard that voice inherits. Opens its own round trip so typed turns get
        the same measured timing evidence as spoken ones. ``attachment_ids``
        (pasted/dropped screenshots, already uploaded) ride the same send; an
        upload on its own never reaches here, so it can never arm speech."""
        rt_id = self.ctrl.open_round_trip(lane_id)
        self.ctrl.note_event(timing.SPEECH_END, lane=lane_id, rt_id=rt_id,
                             how="typed-input")
        tag = {"rt_id": rt_id, "typed": True}
        if composer_ack is not None:
            tag["composer_ack"] = composer_ack
        if attachment_ids:
            tag["attachment_ids"] = list(attachment_ids)
        self.transcribe_to(lane_id, text, tag)

    # ------------------------------------------------------------ CLI lane
    def _send_cli(self, lane_id: str, text: str, clip_tag=None):
        # A new user turn supersedes an older delayed ACK/generation. Its HTTP
        # request may complete, but only the newest token may arm a reply.
        # A send that is then REFUSED delivered nothing: the earlier wait resumes.
        waiting = self.pollers.get(lane_id)
        resume = (dict(waiting.arm_for) if getattr(waiting, "armed", False)
                  and getattr(waiting, "arm_for", None) else None)
        self.ctrl.invalidate_lane(lane_id, "new committed send")
        self.audio.cancel_speak(lane_id, "new committed send")
        pid = (clip_tag or {}).get("pane_id") or self.pane_for(lane_id)
        if not pid:
            self.audio._err(lane_id, "no-pane",
                            "select a session first — nothing was sent")
            return
        epoch = self.ctrl.epoch(lane_id)
        send_token = object()
        self._send_inflight[lane_id] = send_token
        poller = self.pollers[lane_id]
        rt_id = (clip_tag or {}).get("rt_id") or self.ctrl.current_rt(lane_id) \
            or self.ctrl.open_round_trip(lane_id)
        self.ctrl.note_event(timing.SEND_START, lane=lane_id, rt_id=rt_id,
                             pane=pid, chars=len(text),
                             via=("voice" if (clip_tag or {}).get("t") else "typed"))

        typed = bool((clip_tag or {}).get("typed"))
        settled = []

        def settle(sent: bool, why: str = "", ack=None):
            """The typed composer (entry, Send, image chips) is settled EXACTLY ONCE for every
            outcome — accepted, refused, failed, or answered after the lane moved on. Reply
            arming and speech keep their own epoch guards; this only unlocks the box."""
            if not typed or settled:
                return
            settled.append(True)
            done = getattr(self.ctrl, "composer_result", None)
            if done is not None:
                done(lane_id, text, sent=sent, why=why, ack=ack)

        def work():
            try:
                ack = (clip_tag or {}).get("composer_ack")
                images = (clip_tag or {}).get("attachment_ids")
                kw = {}
                if ack is not None:
                    kw["composer_ack"] = ack
                if images:
                    kw["attachment_ids"] = list(images)
                r = self.client.send_turn(pid, text, **kw)
                if epoch != self.ctrl.epoch(lane_id):
                    log.info("[%s] send acked after cancel — stays unspoked", lane_id)
                    self.ctrl.note_event(timing.SENT, lane=lane_id, rt_id=rt_id,
                                         cancelled=True, pane=pid)
                    # the lane moved on (session switch, a newer send): nothing is armed or
                    # spoken for this turn, but the composer that sent it is released — what
                    # reached the terminal is cleared, what did not stays for a retry
                    delivered = bool(r.delivered or (r.ok and r.commit))
                    settle(delivered, "" if delivered else
                           f"kept here — not sent ({r.error or 'refused'})")
                    return
                if r.hermes_approval:
                    self.set_status(lane_id, "⚠ Hermes is waiting for your approval "
                                             "in the pane")
                if r.conflict or r.mixed:
                    # card C: the operator's words are KEPT (back in the message
                    # box) — never cleared, joined or sent twice
                    code = "draft-conflict" if r.conflict else "send-mixed"
                    kind = (r.conflict or {}).get("draft_kind") if r.conflict else ""
                    self.set_status(lane_id, (
                        "not sent — confirm the terminal's input box (Send anyway)"
                        if kind == "unconfirmed" else
                        "not sent — send again" if kind == "hold_lost" else
                        "not sent — strict mode needs the terminal service restarted"
                        if kind == "unguarded" else
                        "not sent — the terminal has an unsent draft")
                        if r.conflict else "sent, but joined with terminal text")
                    self.ctrl.note_event(timing.SENT, lane=lane_id, rt_id=rt_id, ok=False,
                                         error=str(r.error), pane=pid, code=code)
                    self.audio._err(lane_id, code, r.error)
                    amend = getattr(self.ctrl, "amend_you_said", None)
                    if amend is not None:
                        amend(lane_id, (clip_tag or {}).get("said_key", ""),
                              (f"{text}  ✗ not sent (" + {
                                  "unconfirmed": "terminal box unconfirmed",
                                  "hold_lost": "terminal busy, send again",
                                  "unguarded": "strict mode"}.get(
                                      kind, "terminal draft") + ")") if r.conflict else
                              f"{text}  ⚠ joined with terminal text")
                    if r.conflict and resume is not None and not getattr(poller, "armed", True):
                        poller.arm(resume)
                    if r.conflict:
                        unconfirmed = (r.conflict or {}).get("draft_kind") == "unconfirmed"
                        seen = (r.conflict or {}).get("composer_seen")
                        settle(False,
                               why=("kept here — if the terminal box only shows a "
                                    "suggestion, press “Send anyway”" if unconfirmed else
                                    "kept here — send again once the terminal draft "
                                    "is submitted or cleared"),
                               ack=(seen or "") if unconfirmed else None)
                    else:
                        settle(True)        # delivered (joined): never offered again
                    return
                if not r.ok or not r.commit:
                    reason = r.error or "no committed text identity — speech stays off"
                    self.set_status(lane_id, f"send failed: {reason}")
                    # delivered text is never offered for a second send
                    settle(bool(r.delivered), "" if r.delivered else "kept here — not sent")
                    self.ctrl.note_event(timing.SENT, lane=lane_id, rt_id=rt_id,
                                         ok=False, error=str(reason), pane=pid)
                    self.audio._err(lane_id, "send-failed", reason)
                    return
                self.set_status(lane_id, r.notice or "sent ✓")
                lane = self.ctrl.lanes[lane_id]
                if getattr(lane, "voice_state", "") == "error":
                    # an accepted turn clears an older send/voice error on this lane
                    self.audio._set_state(lane_id, "listening" if lane.channel_on else "idle")
                settle(True)
                commit = dict(r.commit or {})
                commit["rt_id"] = rt_id
                self.ctrl.note_event(
                    timing.SENT, lane=lane_id, rt_id=rt_id, ok=True, pane=pid,
                    turn=commit.get("seq"), seq=commit.get("seq"),
                    guard=r.notice or "sent ✓")
                poller.arm(commit)
            except Exception as exc:  # noqa: BLE001 — a crashed send must not wedge the box
                log.warning("[%s] send crashed (%s)", lane_id, exc)
                self.set_status(lane_id, f"send failed: {exc} — check the terminal "
                                         "before sending again")
                settle(False, "kept here — the send failed; check the terminal before "
                              "sending again")
            finally:
                settle(False, "kept here — not sent")   # no-op once settled
                if self._send_inflight.get(lane_id) is send_token:
                    self._send_inflight.pop(lane_id, None)
        threading.Thread(target=work, daemon=True, name=f"send-{lane_id}").start()

    def speak_lane_text(self, lane_id: str, text: str, meta: dict | None = None) -> bool:
        """Called on the GTK thread via idle. Final epoch/visibility checks —
        a reply that lost its turn while queued is never spoken (B1)."""
        if not self.tts_on(lane_id):
            why = ("voice is muted — turn off 🔇 Mute voice to hear it"
                   if self.ctrl.is_muted() else
                   "this head is hidden — show it to hear it"
                   if not self.ctrl.cfg.lane(lane_id).get("visible")
                   else "no session is selected — pick one under TALKING TO")
            if (meta or {}).get("source") == "listen":
                turn = (meta or {}).get("turn") or ""
                self.set_status(lane_id, f"🔇 Listen not played: {why}")
                self.ctrl.note_station_line(
                    lane_id, f"🔊 Listen{f' (turn {turn})' if turn else ''} not played: {why}")
                self.ctrl.note_event("speech_outcome", lane=lane_id, outcome="not_requested",
                                     source="listen", turn=turn, reason=why,
                                     pane=(meta or {}).get("pane", ""),
                                     session=(meta or {}).get("session", ""))
            return False
        if not text.strip():
            lane_arm = self.pollers.get(lane_id)
            if lane_arm:
                lane_arm.armed = False
            return False
        # transcript truth: the model marks the matching reply spoken instead of
        # duplicating a line that is already on screen
        self.ctrl.note_spoken(lane_id, text)
        meta = dict(meta or {})
        if meta.get("source") == "listen":
            # a manual replay is its own timed attempt, never the old round trip
            meta.setdefault("rt_id", self.ctrl.open_round_trip(lane_id, condition="listen"))
        meta.setdefault("pane", self.pane_for(lane_id))
        meta.setdefault("session", self.ctrl.session_for(lane_id))
        # engine + voice are resolved together inside speak() (controller.speech_identity),
        # for THIS request — never a cached pair from an earlier poll
        self.audio.speak(lane_id, text, meta=meta)
        return False   # NEVER True here: GLib.idle_add re-invokes while truthy

    def speak_queued_reply(self, lane_id: str, text: str, epoch: int,
                           pane_id: str, session_id: str, poller=None,
                           arm_for=None, turn=None, reply_hash="",
                           expected_local_turn=None):
        """Final main-loop guard for a reply queued by a worker or poller.

        The transcript is retained when this returns false; only obsolete audio
        is suppressed. Agent turns also remain bound to the exact committed
        send that caused the poll.
        """
        if (self.ctrl.epoch(lane_id) != epoch
                or self.pane_for(lane_id) != pane_id
                or self.ctrl.session_for(lane_id) != session_id
                or not self.tts_on(lane_id)):
            log.info("[%s] queued reply turn=%s dropped: epoch/pane/session changed "
                     "or voice off", lane_id, turn)
            return False
        if (expected_local_turn is not None
                and self._local_active_identity.get(lane_id) != expected_local_turn):
            return False
        if poller is not None:
            if (not poller.armed or poller.arm_for != arm_for
                    or str(poller.spoken_turn or "") != str(turn or "")
                    or poller.last_spoken_hash != reply_hash):
                log.info("[%s] queued reply turn=%s dropped: the poller moved on "
                         "(armed=%s)", lane_id, turn, poller.armed)
                return False
        self.speak_lane_text(lane_id, text, meta={
            "source": "auto", "turn": str(turn or expected_local_turn or ""),
            "pane": pane_id, "session": session_id,
            "rt_id": (arm_for or {}).get("rt_id") or "",
            "origin": (arm_for or {}).get("origin") or ""})
        return False

    # ------------------------------------------------- local-LLM (second head)
    # Card §3: the local head answers from an EXPLICIT, SUPPORTED local service
    # through the shared adapter in heads/backends.py:
    #   * "router" — the installed local model via the llmr OpenAI-compatible
    #     API (`{router_base}/v1/chat/completions`), model id chosen from what
    #     `/v1/models` actually reports as RUNNING;
    #   * "lab"    — the Observatory bake (`/api/heads/lab/chat`, engine truth
    #     from `/api/heads/lab`), kept because it is the other installed option;
    #   * "auto"   — router first, Lab second; BOTH are local. There is no
    #     cloud path in this file and a failure is reported, never substituted.
    # Conversation identity, exact final text and the operator's voice choice are
    # preserved; tool calls and reasoning are display/status only — they are
    # never spoken as assistant prose.
    def _local_identity(self, lane_id: str) -> tuple[str, str]:
        sid = self._baker_sid.get(lane_id) or f"local:{uuid.uuid4().hex[:10]}"
        self._baker_sid[lane_id] = sid
        self.ctrl.set_lane_session(lane_id, sid)
        self._local_turn[lane_id] = self._local_turn.get(lane_id, 0) + 1
        turn = f"{sid}#{self._local_turn[lane_id]}"
        self._local_active_identity[lane_id] = turn
        return sid, turn

    def _send_local_llm(self, lane_id: str, text: str, clip_tag=None):
        self.ctrl.invalidate_lane(lane_id, "new local turn")
        self.audio.cancel_speak(lane_id, "new local turn")
        rt_id = ((clip_tag or {}).get("rt_id")
                 or self.ctrl.current_rt(lane_id)
                 or self.ctrl.open_round_trip(lane_id))
        hist = self._baker_hist.setdefault(lane_id, [])
        sid, turn = self._local_identity(lane_id)
        epoch = self.ctrl.epoch(lane_id)
        self._local_inflight[lane_id] = turn
        local = self.cfg["local"]
        self.ctrl.note_event(timing.SEND_START, lane=lane_id, rt_id=rt_id,
                             chars=len(text), via="local-head",
                             session=sid, turn=turn,
                             backend_wanted=local.get("backend") or "auto",
                             model_wanted=local.get("model") or "(active)")

        def work_inner():
            if self._local_active_identity.get(lane_id) != turn:
                return
            msgs = hist[-12:] + [{"role": "user", "content": text}]
            acc: list[str] = []
            notes: list[str] = []
            tools: list[str] = []
            route: dict = {}
            route_hint = ""
            actual_model = ""
            err_msg, err_code = "", ""

            def display_status(stem: str = ""):
                who = route.get("display") or actual_model or local.get("backend") or "auto"
                self.set_status(lane_id, f"{stem} · {who}" if stem else who)

            display_status("asking local model…")
            # CARD §4 / SU round #5 item 3: SENT must mark the REQUEST being
            # submitted, not the moment the answer finished. Stamping it after
            # the stream made every local model wait read ~0.0001 s, which is an
            # instrumentation artefact. request_issued / request_ack /
            # response_complete are recorded separately now.
            self.ctrl.note_event(timing.REQUEST_SENT, lane=lane_id, rt_id=rt_id,
                                 ok=True, session=sid, turn=turn,
                                 backend=route_hint, chars=len(text))
            acked = {"at": None, "stage": None}
            completed_at = [None]
            try:
                for ev in backends.stream_local_chat(
                        msgs, router_base=self.cfg.get("router_base") or "",
                        observatory_base=self.cfg.get("observatory_base") or "",
                        local=local, timeout=240.0,
                        session_id=str(self._baker_sid.get(lane_id) or "").replace("local:", "")):
                    if self._local_active_identity.get(lane_id) != turn:
                        log.info("[%s] local generation cancelled — nothing spoken", lane_id)
                        self.ctrl.note_event(timing.SENT, lane=lane_id, rt_id=rt_id,
                                             cancelled=True, session=sid, turn=turn)
                        return
                    t = ev.get("type")
                    if t == "route":
                        route = dict(ev)
                        route_hint = str(ev.get("backend") or "") or "auto"
                        if not route.get("ready"):
                            err_code = "no-local-model"
                            err_msg = route.get("reason") or "no local model ready"
                            break
                        continue
                    if t == "meta":
                        if acked["at"] is None:
                            acked["at"] = time.time()
                            acked["stage"] = "response_head"
                            self.ctrl.note_event(timing.REQUEST_ACK, lane=lane_id,
                                                 rt_id=rt_id, ok=True,
                                                 via="response_head",
                                                 session=sid, turn=turn,
                                                 model=str(ev.get("model") or ""))
                        actual_model = str(ev.get("model") or "")
                        if ev.get("session_id") and not str(sid).startswith("local:"):
                            self._baker_sid[lane_id] = str(ev["session_id"])
                        continue
                    if t == "delta":
                        if acked["at"] is None:
                            acked["at"] = time.time()
                            acked["stage"] = "first_delta"
                            self.ctrl.note_event(timing.REQUEST_ACK, lane=lane_id,
                                                 rt_id=rt_id, ok=True,
                                                 via="first_delta",
                                                 session=sid, turn=turn)
                        acc.append(str(ev.get("text") or ""))
                        continue
                    if t == "reason":
                        # chain-of-thought: display/status only, NEVER spoken
                        notes.append(str(ev.get("text") or ""))
                        self.ctrl.lanes[lane_id].agent_phase = "thinking"
                        GLib.idle_add(lambda l=lane_id: self.ctrl.refresh_views())
                        continue
                    if t == "progress":
                        ph = ev.get("phase")
                        if ph in ("thinking", "working"):
                            self.ctrl.lanes[lane_id].agent_phase = ph
                            GLib.idle_add(lambda l=lane_id: self.ctrl.refresh_views())
                        continue
                    if t == "tool_call":
                        # a tool/request dump is never assistant prose
                        tools.append(f"{ev.get('name')}({ev.get('args') or ''})")
                        continue
                    if t == "error":
                        err_code = str(ev.get("code") or "local-error")
                        err_msg = str(ev.get("message") or "local model error")
                        break
            except Exception as e:                       # adapter blew up
                err_code, err_msg = type(e).__name__, str(e)

            if self._local_active_identity.get(lane_id) != turn:
                return      # a newer local turn/session owns this lane
            reply = strip_memory_citations("".join(acc)).strip()
            backend = route.get("backend") or ""
            shown_model = actual_model or route.get("model") or ""
            if shown_model:
                self.ctrl.set_lane_engine(lane_id, shown_model)
            self.ctrl.note_context(lane_id, backend=backend or "(none)",
                                    model=shown_model or route.get("model") or "",
                                    model_requested=local.get("model") or "(active)",
                                    session=sid, turn=turn,
                                    router_base=self.cfg.get("router_base") or "")
            if err_msg:
                # HONEST failure: name the backend that failed, keep the
                # conversation, do not silently try a different provider.
                self.ctrl.note_event(timing.SENT, lane=lane_id, rt_id=rt_id,
                                     ok=False, error=err_msg, code=err_code,
                                     backend=backend, model=shown_model, session=sid,
                                     turn=turn)
                self.set_status(lane_id, f"local model failed: {err_msg}")
                self.audio._err(lane_id, err_code or "local-failed", err_msg)
                return
            if tools and not reply:
                self.set_status(lane_id, "tool call only — nothing to speak "
                                         f"({'; '.join(tools)[:120]})")
                return
            if not reply:
                self.set_status(lane_id, f"{backend or 'local'} returned no text")
                return
            self.ctrl.note_event(timing.RESPONSE_COMPLETE, lane=lane_id,
                                 rt_id=rt_id, ok=True, backend=backend,
                                 model=shown_model, session=sid, turn=turn,
                                 chars=len(reply),
                                 note=("generation wall is REQUEST_SENT -> "
                                       "RESPONSE_COMPLETE, never SENT -> "
                                       "FINAL_READY for this lane"))
            self.ctrl.note_event(timing.FINAL_READY, lane=lane_id, rt_id=rt_id,
                                 turn=turn, reply_hash=hashlib.sha1(
                                     reply.encode()).hexdigest()[:12],
                                 reply_source="local_head", source=backend,
                                 model=shown_model, chars=len(reply),
                                 final_flag=True, session=sid)
            self.set_status(lane_id, f"{backend or 'local'} · {shown_model or 'model'} replied")
            hist.extend([{"role": "user", "content": text},
                         {"role": "assistant", "content": reply}])
            del hist[:-24]
            # the reply text goes to the transcript FIRST (identical identity
            # rules as the agent lane), then to speech — one entry per turn
            self.ctrl.note_reply_from(lane_id, {
                "text": reply, "complete": True, "final": True,
                "turn": turn, "hash": hashlib.sha1(reply.encode()).hexdigest()[:12],
                "source": backend or "local", "reply_source": "local_head",
                "role": "assistant", "progress": (" · ".join(notes))[:400] if notes else ""})
            session_now = self.ctrl.session_for(lane_id)
            pane_now = self.pane_for(lane_id)
            GLib.idle_add(lambda t=reply, l=lane_id, e=epoch, p=pane_now,
                          s=session_now, turn_id=turn:
                          self.speak_queued_reply(l, t, e, p, s,
                                                  expected_local_turn=turn_id))

        def work():
            try:
                work_inner()
            finally:
                if self._local_inflight.get(lane_id) == turn:
                    self._local_inflight.pop(lane_id, None)

        threading.Thread(target=work, daemon=True, name="local-head-chat").start()

    def _lab_ping(self):
        return backends.lab_ping(self.cfg["observatory_base"])

    # ----------------------------------------------------------- lifecycle
    def note_selection_changed(self, lane_id: str):
        """Pane selection (Station combo / feed guess) changed: bump epoch and
        re-baseline so the pre-existing reply is never read aloud."""
        p = self.pollers.get(lane_id)
        if p:
            p.baselined = False
            p.disarm()
        self.ctrl.invalidate_lane(lane_id, "pane switched")
        self.local_session_changed(lane_id)
        self.audio.cancel_speak(lane_id, "pane switched")
        if p:
            threading.Thread(target=p.baseline, daemon=True).start()

    def shutdown(self):
        for p in self.pollers.values():
            p.stop.set()

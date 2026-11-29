"""One Station lane column (operator design 2026-10-23): lane label, the locked
head with its round controls and state chip, the target bar (TALKING TO /
SESSION, HEAD, earlier sessions), the Quantum-HUD chat card (station_chat) and
the composer dock. The lane's LaneTranscript (controller) owns the conversation;
this is a view over it."""
from __future__ import annotations

import logging
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from . import themes
from .station_widgets import _hc, _no_wheel, _set_text, _shrink_combo
from .transcript import ERROR, SPOKEN, SYSTEM, YOU, LaneTranscript

log = logging.getLogger("heads.station")


class LanePanel:
    """VIEW over the lane's LaneTranscript (the model owns the conversation).

    Nothing is stored in the widget any more: `show_reply` records through the
    shared controller model and this class only mirrors it into the TextView, so
    a reply arriving while the Station is hidden is neither lost (it stays in
    the model) nor double-inserted (rendering is idempotent), and a reopened
    Station replays the current conversation including its latest reply.
    """

    def __init__(self, st, lane_id: str, title: str):
        self.st = st
        self.lane_id = lane_id
        self._syncing = False
        self._rendered_keys = ()
        self._rendered_lines = []
        self._rendered_entries = []
        self._model = None            # resolved lazily — see model()
        local = lane_id == "local_llm"
        # ONE column per lane (operator design 2026-10-23): label, locked head
        # with its round controls and state chip, then the target bar and the
        # Quantum-HUD chat card underneath. The two lanes stand side by side,
        # so the heads form a row on the scene and the chats sit below them.
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        _hc(outer, "hc-lane", "hc-lane-local" if local else "hc-lane-agent")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_halign(Gtk.Align.CENTER)
        outer.pack_start(box, False, False, 0)
        self.head_col = box
        lab = Gtk.Label(label="LOCAL LLM" if local else "CODING AGENT")
        lab.get_style_context().add_class("hc-lane-label")
        lab.set_halign(Gtk.Align.CENTER)
        box.pack_start(lab, False, False, 0)
        self.title_lbl = lab

        # the LOCKED head (StationHead) or the "head is off" card lives here;
        # StationWindow.sync_heads() fills it from the controller's lane state
        self.head_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.head_slot.set_halign(Gtk.Align.CENTER)
        box.pack_start(self.head_slot, False, False, 0)
        self.head = None
        self.off_card = None

        # state chip (old HologramChat's round status under each head)
        state = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        state.get_style_context().add_class("hc-state")
        state.set_halign(Gtk.Align.CENTER)
        self.state_lbl = Gtk.Label(label="● IDLE")
        self.state_lbl.get_style_context().add_class("hc-state-title")
        self.status_lbl = Gtk.Label()
        self.status_lbl.get_style_context().add_class("hc-state-sub")
        # wrap, never ellipsize: both at once trips Pango (NULL layout
        # criticals seen live when a reply landed) and hides the reason text
        self.status_lbl.set_line_wrap(True)
        self.status_lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.status_lbl.set_justify(Gtk.Justification.CENTER)
        self.status_lbl.set_max_width_chars(46)
        self.status_lbl.set_width_chars(1)
        self.status_lbl.set_selectable(True)
        state.pack_start(self.state_lbl, False, False, 0)
        state.pack_start(self.status_lbl, False, False, 0)
        box.pack_start(state, False, False, 0)
        self.state_box = state

        chat = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        outer.pack_start(chat, True, True, 0)
        self.chat_col = chat

        # target bar — TALKING TO (agent) / SESSION (local) · HEAD · state
        row = Gtk.Box(spacing=10)
        _hc(row, "hc-pick-bar")
        fl = Gtk.Label(label="SESSION" if local else "TALKING TO")
        fl.get_style_context().add_class("hc-field-label")
        row.pack_start(fl, False, False, 0)
        self.pane_combo = Gtk.ComboBoxText()
        _shrink_combo(self.pane_combo, 14)
        self.pane_combo.connect("changed", self.on_pane_changed)
        # a stray wheel must never re-target the voice to another session
        _no_wheel(self.pane_combo)
        self.local_lbl = Gtk.Label(xalign=0)
        self.local_lbl.set_line_wrap(True)
        self.local_lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.local_lbl.set_selectable(True)
        self.local_lbl.set_max_width_chars(40)
        self.local_lbl.set_width_chars(1)
        self.local_lbl.set_lines(-1)
        self.local_lbl.get_style_context().add_class("hc-card-note")
        row.pack_start(self.local_lbl if local else self.pane_combo, True, True, 0)
        chip = Gtk.Box(spacing=6)
        _hc(chip, "hc-head-chip")
        hl = Gtk.Label(label="HEAD")
        _hc(hl, "hc-head-chip-label")
        self.head_name_lbl = Gtk.Label(label=st.ctrl.lanes[lane_id].head_name or "—")
        _hc(self.head_name_lbl, "hc-head-name")
        chip.pack_start(hl, False, False, 0)
        chip.pack_start(self.head_name_lbl, False, False, 0)
        row.pack_start(chip, False, False, 0)
        self.all_sessions_chk = Gtk.CheckButton(label="earlier")
        self.all_sessions_chk.set_tooltip_text(
            "Off: only the conversation of the session selected here (no cross-session "
            "leak). On: everything this lane recorded since launch.")
        self.all_sessions_chk.connect("toggled", lambda b: self.render(force=True))
        row.pack_end(self.all_sessions_chk, False, False, 0)
        chat.pack_start(row, False, False, 0)
        self.spawn_row = row

        # the chat card: Quantum HUD transcript (WebKit) + composer dock
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        _hc(card, "hc-chat-card")
        from .station_chat import ChatView
        self.chat = ChatView(lane_id,
                             "Talk to the local model — type below or hold 🎙 on the head."
                             if local else
                             "Pick a session above, then type below or hold 🎙 on the head.",
                             on_copy=self._copy_entry, on_listen=self._listen_entry,
                             theme=themes.theme_key(st.cfg))
        self.transcript = self.chat.widget
        self.transcript.set_size_request(-1, 300)
        self.transcript_scroll = None
        card.pack_start(self.transcript, True, True, 0)

        dock = Gtk.Box(spacing=8)
        _hc(dock, "hc-dock")
        wrap = Gtk.Overlay()
        self.entry = Gtk.Entry()
        self.entry.set_placeholder_text("type a message to the local model…" if local
                                        else "type a message to the agent… (Ctrl+V or drop "
                                             "a screenshot to attach it)")
        self.entry.set_width_chars(8)
        _hc(self.entry, "hc-dock-input")
        self.entry.connect("activate", self.on_typed_send)
        wrap.add(self.entry)
        # screenshot paste / drop (agent lane only — the local model has no image door): chips
        # above the dock, uploaded to the Observatory's store, sent as ids on Send
        self.attach = None
        if not local:
            from .station_attach import AttachRail
            self.attach = AttachRail(self)
            card.pack_start(self.attach.widget, False, False, 0)
            self.entry.connect("paste-clipboard", self.attach.on_paste_clipboard)
            self.attach.setup_drop(dock, self.entry)
        hint = Gtk.Label(label="Enter ↵")
        _hc(hint, "hc-dock-hint")
        hint.set_halign(Gtk.Align.END)
        hint.set_valign(Gtk.Align.CENTER)
        hint.set_margin_end(10)
        wrap.add_overlay(hint)
        wrap.set_overlay_pass_through(hint, True)
        dock.pack_start(wrap, True, True, 0)
        send = Gtk.Button(label="Send")
        _hc(send, "hc-btn", "hc-send")
        send.connect("clicked", self.on_typed_send)
        dock.pack_start(send, False, False, 0)
        self.send_btn = send
        # shown only after an "unconfirmed" refusal: the terminal service cannot tell the
        # text in the terminal's box from a grey suggestion; the operator decides
        anyway = Gtk.Button(label="Send anyway")
        _hc(anyway, "hc-btn", "hc-dock-btn")
        anyway.set_tooltip_text("The terminal's input box only shows a suggestion (or is "
                                "empty): send this message anyway")
        anyway.connect("clicked", self.on_send_anyway)
        anyway.set_no_show_all(True)
        dock.pack_start(anyway, False, False, 0)
        self.anyway_btn = anyway
        soft = Gtk.Button(label="Stop")
        _hc(soft, "hc-btn", "hc-dock-btn")
        soft.set_tooltip_text("Escape (interrupt): sent by the server only while the pane is PROCESSING")
        soft.connect("clicked", lambda b: st.stop_lane(lane_id, hard=False))
        dock.pack_start(soft, False, False, 0)
        hardb = Gtk.Button(label="Abort")
        _hc(hardb, "hc-btn", "danger", "hc-dock-btn")
        hardb.set_tooltip_text("Ctrl-C (abort): server-side PROCESSING re-check first")
        hardb.connect("clicked", lambda b: st.stop_lane(lane_id, hard=True))
        dock.pack_start(hardb, False, False, 0)
        card.pack_start(dock, False, False, 0)
        chat.pack_start(card, True, True, 0)

        self.widget = outer
        self.apply_settings()

    def set_side_by_side(self, side: bool):
        """Kept for callers: a lane is always one column (head above chat)."""
        return None

    # ------------------------------------------------------------ chat tools
    def _entry_at(self, index: int):
        rows = getattr(self, "_rendered_entries", None) or []
        return rows[index] if 0 <= index < len(rows) else None

    def _copy_entry(self, index: int):
        e = self._entry_at(index)
        if e is None:
            return
        text = (e.meta or {}).get("raw") or e.text
        try:
            Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1)
        except Exception:
            log.debug("copy failed", exc_info=True)

    def _listen_entry(self, index: int):
        """Speak this reply on demand through the lane's own voice. The attempt
        carries THIS reply's identity (turn, session, pane) and source "listen",
        so its outcome — played, refused while muted, output missing — is
        reported for the reply that was clicked (same TTS gate as automatic
        speech: a muted lane says why instead of staying silent)."""
        e = self._entry_at(index)
        flow = getattr(self._ctrl(), "flow", None)
        speak = getattr(flow, "speak_lane_text", None)
        if e is None or not callable(speak):
            return
        turn = str(e.turn or "")
        if turn.startswith(("t:", "seq:", "p:")):
            turn = turn.split(":", 1)[1]
        speak(self.lane_id, e.text, meta={
            "source": "listen", "turn": turn, "session": e.session_id,
            "pane": e.session_id if self.lane_id == "cli" else "",
            "entry": e.key})

    def agent_name(self) -> str:
        if self.lane_id == "local_llm":
            lane = self.st.ctrl.lanes[self.lane_id]
            return lane.engine or self.st.ctrl.lane_engine("local_llm") or "local model"
        try:
            text = self.pane_combo.get_active_text() or ""
        except Exception:
            text = ""
        return "" if text.startswith("—") else text or "agent"

    # ------------------------------------------------------------- head slot
    def set_head(self, head):
        """Mount the locked StationHead (or the second-head-off card)."""
        for c in self.head_slot.get_children():
            self.head_slot.remove(c)
        self.head = head
        if head is not None:
            self.head_slot.pack_start(head, False, False, 0)
            self.head_slot.pack_start(head.pill, False, False, 0)
            head.pill.set_halign(Gtk.Align.CENTER)
            self.off_card = None
        else:
            # a lane whose head is off is not drawn at all: the visible lane is
            # centred and StationWindow offers a "Show … head" button for it
            self.off_card = None
        self.head_slot.show_all()
        # a lane without a head keeps only its compact "off" card
        for part in (self.chat_col, self.state_box):
            part.set_no_show_all(head is None)
            if head is None:
                part.hide()
            else:
                part.show_all()

    # ------------------------------------------------------------------ sync
    def apply_settings(self):
        cfg = self.st.cfg
        self._syncing = True
        try:
            pane_id = self.st.ctrl.lanes[self.lane_id].pane_id
            self.pane_combo.remove_all()
            self.pane_combo.append("", "— select a live agent session —")
            if self.lane_id == "cli":
                try:
                    for p in self.st.client.terminals():
                        if p.get("dead"):
                            continue
                        name = p.get("title") or p.get("command") or "?"
                        self.pane_combo.append(p["pane_id"],
                                               f"{name} · {p['pane_id']}"
                                               + (" · approval waiting" if p.get("hermes_approval") else ""))
                except Exception:
                    pass
            if pane_id and self.pane_combo.get_model() is not None:
                found = False
                model = self.pane_combo.get_model()
                for i in range(len(model)):
                    if model[i][1] == pane_id:
                        found = True
                        break
                if not found:
                    self.pane_combo.append(pane_id, f"pinned test pane · {pane_id}")
                    found = True
                if found:
                    self.pane_combo.set_active_id(pane_id)
        finally:
            self._syncing = False
        self.set_status(self.st.ctrl.lanes[self.lane_id].status)

    # ----------------------------------------------------------------- model
    def _ctrl(self):
        return getattr(getattr(self, "st", None), "ctrl", None)

    def model(self) -> LaneTranscript:
        """The shared per-lane model when a controller exists; a private one
        otherwise (headless views/tests must never silently show an empty
        transcript just because no controller was wired)."""
        m = getattr(self, "_model", None)
        if isinstance(m, LaneTranscript):
            return m
        ctrl = self._ctrl()
        getter = getattr(ctrl, "transcript", None)
        m = getter(self.lane_id) if callable(getter) else None
        if not isinstance(m, LaneTranscript):
            m = LaneTranscript(getattr(self, "lane_id", "cli"))
        self._model = m
        return m

    def _session_id(self) -> str:
        ctrl = self._ctrl()
        getter = getattr(ctrl, "session_for", None)
        if callable(getter):
            sid = getter(self.lane_id)
            if sid:
                return str(sid)
        m = self.model()
        if not m.session_id:
            # a view without a controller still needs a session identity that
            # matches what it records, or its own lines would filter themselves
            m.set_session(f"{getattr(self, 'lane_id', 'cli')}:view")
        return m.session_id

    # ------------------------------------------------------------------ ops
    def on_pane_changed(self, combo):
        if self._syncing:
            return
        pid = combo.get_active_id()
        if pid:
            was = self.st.ctrl.lanes[self.lane_id].pane_id
            if self.lane_id == "cli" and pid != was and not self._pane_live(pid):
                # the list was built earlier; a session that has since closed
                # is refused, and the list is rebuilt on the current session
                log.warning("[%s] TALKING TO refused %s (closed); stays on %s",
                            self.lane_id, pid, was or "-")
                self.st.ctrl.note_station_line(
                    self.lane_id, f"session {pid} has closed — not selected; "
                                  "the session list was refreshed")
                GLib.idle_add(self._reapply_settings)
                return
            log.info("[%s] TALKING TO changed %s -> %s", self.lane_id, was or "-", pid)
            self.st.ctrl.set_lane_pane(self.lane_id, pid)
            if self.st.ctrl.flow:
                self.st.ctrl.flow.note_selection_changed(self.lane_id)
            if getattr(self, "attach", None) is not None:
                self.attach.pane_changed()   # chips stay with the session they were made for
            self.render(force=True)     # the view follows the new session

    def _pane_live(self, pid: str) -> bool:
        if not getattr(self.st, "client", None):
            return True     # no provider to ask: the operator's pick stands
        try:
            p = self.st.client.pane_state(pid)
        except Exception:
            return False
        return bool(p) and not p.get("dead")

    def _reapply_settings(self):
        self.apply_settings()
        return False

    _sending = ""
    _sending_at = 0.0

    def on_typed_send(self, *_):
        """The typed text STAYS in the box until the send is accepted (card C):
        a refused send (an unsent draft in the terminal) keeps it for a retry,
        and a second Enter while one send is in flight is ignored, so the same
        message is never sent twice. Attached images ride the same send and,
        like the text, are cleared only once it is accepted."""
        text = self.entry.get_text().strip()
        ids, problem = self.attach.for_send() if self.attach is not None else ([], "")
        if problem:
            self.set_status(problem)
            return
        if not text and not ids:
            return
        if self._sending and time.monotonic() - self._sending_at < 30.0:
            return
        self._sending, self._sending_at = text or "🖼", time.monotonic()
        self._ack = None
        if self.anyway_btn is not None:
            self.anyway_btn.hide()
        self.entry.set_sensitive(False)
        self.send_btn.set_sensitive(False)
        self._dispatch(text, ids)

    def _dispatch(self, text: str, ids: list, ack: str | None = None):
        kw = {}
        if ack is not None:
            kw["composer_ack"] = ack
        if ids:
            self.attach.begin_send(ids)
            kw["attachment_ids"] = ids
        self.st.send_typed(self.lane_id, text, **kw)

    def sync_send_state(self):
        """Send waits while an image uploads or a send is in flight."""
        busy = bool(self._sending) or (self.attach is not None and self.attach.busy())
        self.send_btn.set_sensitive(not busy)

    _ack = None
    anyway_btn = None

    def on_send_anyway(self, *_):
        """The operator's deliberate resolution of an 'unconfirmed' refusal: resend with the
        exact input-box text they were shown; the server re-reads the box and refuses again
        if it changed."""
        text = self.entry.get_text().strip()
        ack, self._ack = self._ack, None
        if self.anyway_btn is not None:
            self.anyway_btn.hide()
        ids, problem = self.attach.for_send() if self.attach is not None else ([], "")
        if (not text and not ids) or ack is None or problem:
            return
        if self._sending and time.monotonic() - self._sending_at < 30.0:
            return
        self._sending, self._sending_at = text or "🖼", time.monotonic()
        self.entry.set_sensitive(False)
        self.send_btn.set_sensitive(False)
        self._dispatch(text, ids, ack=ack)

    def composer_result(self, text: str, sent: bool, why: str = "", ack: str | None = None):
        typed = self._sending
        self._sending = ""
        self.entry.set_sensitive(True)
        self.send_btn.set_sensitive(True)
        attach = getattr(self, "attach", None)
        if attach is not None and attach.sending:
            attach.end_send(sent)        # chips clear only with an accepted send
        self._ack = None if sent else ack
        if self.anyway_btn is not None:
            if self._ack is not None:
                self.anyway_btn.show()
            else:
                self.anyway_btn.hide()
        cur = self.entry.get_text().strip()
        if sent:
            if cur == text.strip():
                self.entry.set_text("")
            self.entry.set_tooltip_text(None)
        else:
            if not cur:
                self.entry.set_text(text)       # a dictated message comes back here too
            self.entry.set_tooltip_text(why or "not sent")
        if typed or not sent:
            self.entry.grab_focus()

    _LINE_KINDS = {"you said": YOU, "spoken": SPOKEN, "station": SYSTEM,
                   "error": ERROR}

    # Class-level defaults so a partially-built panel (the train reproducer and
    # the focused tests construct LanePanel without a display, deliberately
    # skipping widget setup) still renders from the model instead of crashing.
    # Each instance replaces them in __init__; they are never mutated in place.
    _rendered_keys = ()
    _rendered_lines = ()
    _rendered_entries = ()
    _model = None
    all_sessions_chk = None
    chat = None
    attach = None

    def append_line(self, who: str, text: str):
        """Record a line in the MODEL (never dropped by window visibility) and
        mirror it into the view when the Station is showing."""
        if who.startswith("reply"):
            ident = f"line:{abs(hash(text)) & 0xFFFFFFFF:x}"
            return self.show_reply({"text": text, "source": who, "hash": ident,
                                    "turn": ident, "complete": True})
        kind = self._LINE_KINDS.get(who, SYSTEM)
        ctrl = self._ctrl()
        note = getattr(ctrl, "note_station_line", None)
        if callable(note):
            note(self.lane_id, f"[{who}] {text}", kind)
        else:
            self.model().note_line(self._session_id(), kind, text,
                                   dedupe_key=f"{kind}:{time.time_ns()}")
        self.render()
        return True

    def show_reply(self, d: dict):
        """Record one latest_reply read (see LaneTranscript.note_reply).

        Identity is (session, lane, COMMITTED TURN) — the reply hash is only the
        content identity inside that entry. So: the same turn re-read by the
        200 ms poller lands once, a partial answer grows into its final form in
        place, and two different turns that answer with identical text each get
        their own entry (the d71da0b hash-only dedupe collapsed them)."""
        ctrl = self._ctrl()
        note = getattr(ctrl, "note_reply_from", None)
        if callable(note):
            note(self.lane_id, d)
        else:
            self.model().note_reply(self._session_id(), d)
        self.render()

    def render(self, force: bool = False):
        """Mirror the model into the TextView. Idempotent, append-optimised, and
        a no-op while hidden — but a hidden render NEVER marks anything as
        shown, so the next render after reopen replays whatever the model holds
        (that is the second half of the card §1 fix)."""
        if not self._visible_station():
            return False
        if self.attach is not None:
            self.attach.follow_pane()    # the session changed elsewhere: show its chips
        m = self.model()
        chk = getattr(self, "all_sessions_chk", None)
        scope = None if (chk is not None and chk.get_active()) else "current"
        entries = m.visible_entries(scope)
        # text too: an amended line (e.g. "✗ not sent") keeps its key
        keys = tuple((e.key, e.identity, e.state, e.text) for e in entries)
        if keys == self._rendered_keys and not force:
            return False
        lines = [e.line() for e in entries]
        chat = getattr(self, "chat", None)
        if chat is not None:
            # the Quantum-HUD chat page re-renders the whole (bounded) list
            from .station_chat import render_items
            chat.show(render_items(entries, self.agent_name()))
            self._rendered_entries = list(entries)
            self._rendered_keys = keys
            self._rendered_lines = lines
            return True
        # Only a pure tail-append can be inserted incrementally; anything else
        # (session switch, a partial entry growing into its final text, an
        # eviction by capacity) is a clean redraw so no stale text survives.
        appended_only = (not force and bool(self._rendered_keys)
                         and len(keys) >= len(self._rendered_keys)
                         and keys[:len(self._rendered_keys)] == self._rendered_keys)
        new = lines[len(self._rendered_lines):] if appended_only else lines
        try:
            buf = self.transcript.get_buffer()
        except Exception:
            return False
        if not appended_only:
            try:
                buf.delete(buf.get_start_iter(), buf.get_end_iter())
            except Exception:
                pass        # minimal adapters implement insert() only
        for ln in new:
            buf.insert(buf.get_end_iter(), ln + "\n")
        if new:
            self._scroll_to_end()
        self._rendered_keys = keys
        self._rendered_lines = lines
        return True

    def _scroll_to_end(self):
        try:
            scr = self.transcript.get_parent()
            while scr is not None and not isinstance(scr, Gtk.ScrolledWindow):
                scr = scr.get_parent()
            if scr is not None:
                adj = scr.get_vadjustment()
                adj.set_value(adj.get_upper() - adj.get_page_size())
        except Exception:
            pass

    def latest_reply_text(self) -> str:
        e = self.model().latest_reply(self._session_id())
        return e.text if e else ""

    def _visible_station(self):
        return self.st._visible

    _STATE_WORDS = {"recording": "RECORDING", "transcribing": "TRANSCRIBING",
                    "listening": "LISTENING", "muted": "MUTED", "error": "VOICE ERROR"}

    def set_status(self, text: str):
        """State chip: one short state word (voice state wins over agent phase)
        plus the human status line, with the microphone truth in front when the
        input is not a normal usable microphone."""
        lane = self.st.ctrl.lanes[self.lane_id]
        truth = self.st.mic_truth()
        voice = self.st.ctrl.voice_state(self.lane_id) if hasattr(
            self.st.ctrl, "voice_state") else lane.voice_state
        word = self._STATE_WORDS.get(voice) or (lane.phase() or "idle").upper()
        if lane.channel_on and voice not in ("recording", "transcribing", "error"):
            word = "CHANNEL OPEN"
        _set_text(self.state_lbl, "● " + word)
        sub = text or ""
        if self.lane_id == "local_llm":
            model = lane.engine or self.st.ctrl.lane_engine("local_llm") or ""
            if model and model not in sub:
                sub = (sub + "  ·  " if sub else "") + model
        from .station import mic_problem
        problem = mic_problem(truth) if truth.get("state") == "ok" else None
        out = truth.get("output") or {}
        if truth.get("test_input"):
            sub = "⚠ TEST INPUT (computer playback)  ·  " + sub
        elif problem:
            sub = problem[0] + "  ·  " + sub
        elif truth.get("state") and truth.get("state") not in ("ok", "test_input"):
            sub = "🎤 choose a microphone in Settings  ·  " + sub
        elif lane.channel_on and voice == "listening":
            sub = "listening — waiting for you to speak  ·  " + sub
        if out and not out.get("playable"):
            sub = f"🔈 speaker {str(out.get('state') or '').replace('_', ' ')}  ·  " + sub
        _set_text(self.status_lbl, sub.strip(" ·") or "ready")
        tip = truth.get("reason") or truth.get("label") or ""
        if self.status_lbl.get_tooltip_text() != (tip or None):
            self.status_lbl.set_tooltip_text(tip)

"""TalkClient — pane/session reads + guarded sends for the heads.

Every Observatory call goes through the heads' own API, `/api/heads/…`
(agent_observatory/docs/heads_api.md). Each of its routes delegates to the
handler /talk uses, so the reply-arrival contract is the REAL /talk one:
`GET /api/heads/sessions/<pane_id>/reply` (= /api/session_log/<pane>/latest_reply)
with the arm/commit turn identity (app.js sendToPane 6128-6163, baselineSession
6448-6456, pollReply 6462-6561). Guards are never weakened: every text send
carries guard_approval:true and the server re-reads the pane per write.
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import quote

log = logging.getLogger("heads.session")

# The ONLY Observatory API the heads call (the avatar documents under /head_animator/ are page
# assets the WebKit views load, not API). backends.py and controller.py use these too.
HEADS_API = "/api/heads"
ASSIGNMENTS = HEADS_API + "/assignments"
SESSIONS = HEADS_API + "/sessions"
LAB = HEADS_API + "/lab"
LAB_THINKING = LAB + "/thinking"
LAB_SESSION = LAB + "/session"
LAB_CHAT = LAB + "/chat"
# HologramChat speech settings (the canonical, server-owned preference) and the speaking
# engines' readiness + their allowlisted Install/Repair/Start/Restart door.
VOICE_SETTINGS = HEADS_API + "/voice_settings"
VOICE_ENGINES = HEADS_API + "/voice_engines"
VOICE_JOBS = HEADS_API + "/voice_jobs"


def session_route(pane_id: str, leaf: str) -> str:
    """/api/heads/sessions/<pane>/<leaf> (send · stop · reply · inputs)."""
    return f"{SESSIONS}/{quote(str(pane_id), safe='')}/{leaf}"

MEMORY_CITE_RE = re.compile(r"(?:⟨|<)\s*memory\b[^<>⟩]*?(?:⟩|>|/>)\s*")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_>]")
BOXDRAW_RE = re.compile(r"[╭─┬╆▒│╴╯╰├┤┌┐└┘═║]")


def strip_memory_citations(text: str) -> str:
    """The card requires internal memory-citation XML out of spoken/visible
    answers while keeping legitimate prose."""
    return MEMORY_CITE_RE.sub("", text or "").strip()


def strip_ansi(s: str) -> str:
    return ANSI_RE.sub("", s or "")


def strip_copyable(text: str) -> str:
    """Port of copyableText: fenced blocks -> first line, 4-space blocks dropped."""
    def fence(m):
        first = ""
        for ln in m.group(0).splitlines()[1:]:
            if ln.strip():
                first = ln.strip()
                break
        return first
    t = re.sub(r"```(?:[^\n]*)\n[\s\S]*?```", fence, text or "")
    t = re.sub(r"(?m)^(?:    [^\n]*\n?)+", "", t)
    return t.strip()


def visible_copy_tail(copy_text: str, reply_text: str) -> str:
    """Port of visibleCopyTail: pane tail minus box frames / prompt chrome."""
    t = strip_ansi(copy_text or "")
    lines = [ln for ln in t.splitlines() if not BOXDRAW_RE.search(ln)]
    t = "\n".join(lines).strip()
    if not t:
        return ""
    if "❯" in t:
        segs = [seg.strip("\n") for seg in t.split("❯")]
        # the freshest NON-empty segment wins: while a prompt is settling the
        # tail ends "…reply\n❯ " — an empty final segment must NOT collapse the
        # answer to the bare prompt glyph (AU-round regression)
        for seg in reversed(segs):
            body = seg.strip()
            if body:
                return body.splitlines()[-1].strip()
    r = (reply_text or "").strip()
    if r and t.endswith(r):
        before = t[: len(t) - len(r)].strip()
        return before.splitlines()[-1].strip() if before else ""
    lines2 = [ln.strip() for ln in t.splitlines() if ln.strip()]
    return lines2[-1] if lines2 else ""


@dataclass
class SendResult:
    ok: bool
    delivered: bool = False
    hermes_approval: bool = False
    commit: dict | None = None     # {seq,text,at} — ptyd's ledger identity
    error: str = ""
    notice: str = ""
    conflict: dict | None = None   # unsent terminal draft refused the send (card C)
    mixed: bool = False            # submitted, but joined with someone else's text


class TalkClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.base = cfg["observatory_base"].rstrip("/")

    # ------------------------------------------------------------- plumbing
    def _req(self, method: str, path: str, payload: dict | None = None,
             timeout: float = 15.0):
        url = self.base + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json"} if data
            else {"Cache-Control": "no-store"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode() or "{}")
        except HTTPError as e:
            try:
                body = json.loads(e.read().decode() or "{}")
            except Exception:
                body = {"ok": False, "error": str(e)}
            return e.code, body
        except Exception as e:
            return 0, {"ok": False, "error": str(e)}

    # ------------------------------------------------------------- panes
    def terminals(self) -> list[dict]:
        status, d = self._req("GET", SESSIONS, timeout=8)
        return (d.get("terminals") or []) if status == 200 else []

    def pane_state(self, pane_id: str) -> dict | None:
        for p in self.terminals():
            if p.get("pane_id") == pane_id:
                return p
        return None

    def spawn_pane(self, agent_kind: str = "claude") -> tuple[bool, dict]:
        """Fixed-argv agent panes only, per POST /api/heads/sessions (the
        server's /api/terminal/new allowlist decides: claude, codex, opencode,
        qwen, antigravity, hermes, grok, kimi)."""
        status, d = self._req("POST", SESSIONS,
                              {"agent": agent_kind, "split": "window"}, timeout=25)
        panes = (d.get("panes") or []) if isinstance(d, dict) else []
        if panes:
            return status == 200, panes[0]
        pid = d.get("pane_id") if isinstance(d, dict) else None
        return bool(status == 200 and pid), ({"pane_id": pid} if pid else {})

    # ------------------------------------------------- local model (LLM Lab)
    def lab_ping(self) -> dict:
        """Cheap LLM-Lab readiness: {ready, model, thinking} (no GPU query)."""
        status, d = self._req("GET", LAB, timeout=4)
        return d if status == 200 and isinstance(d, dict) else {"ready": False}

    def spawn_local_lab(self) -> tuple[bool, dict]:
        """The "+ Local" spawn: the server resolves the Lab's LOADED model (no
        client-sent model name), exactly like the browser button."""
        status, d = self._req("POST", LAB_SESSION, {}, timeout=30)
        d = d if isinstance(d, dict) else {}
        return bool(status == 200 and d.get("ok")), d

    def set_thinking(self, on: bool) -> tuple[bool, dict]:
        """The shared Thinking toggle (the server relaunches the loaded model)."""
        status, d = self._req("POST", LAB_THINKING, {"on": bool(on)}, timeout=30)
        d = d if isinstance(d, dict) else {}
        return bool(status == 200 and d.get("ok")), d

    # ------------------------------------------------- speaking engines
    def voice_engines(self) -> dict:
        """Both speaking engines' readiness and the selected one (read-only)."""
        status, d = self._req("GET", VOICE_ENGINES, timeout=6)
        return d if status == 200 and isinstance(d, dict) else {
            "ok": False, "error": (d or {}).get("error") or "the Observatory is not reachable"}

    def voice_engine_action(self, engine: str, action: str,
                            start_after: bool = False) -> tuple[bool, dict]:
        """One allowlisted operation (install/repair/start/restart/stop/cancel/validate-legacy)
        as a tracked server job; a repeat while it runs joins the same job."""
        status, d = self._req("POST", f"{VOICE_ENGINES}/{quote(engine, safe='')}/"
                                      f"{quote(action, safe='')}",
                              {"start_after": bool(start_after)}, timeout=10)
        d = d if isinstance(d, dict) else {}
        return bool(status == 202 and d.get("ok")), d

    # ------------------------------------------------- image attachments
    def image_support(self, pane_id: str) -> dict:
        """Can this pane take an image turn (the Observatory's Phase-0 adapter
        table)? {enabled, cli, reason, image_only, limits: {max_per_turn, …}} — and
        ``max_images`` only for a CLI with a recorded failing test."""
        status, d = self._req("GET", session_route(pane_id, "image_support"), timeout=8)
        if status == 200 and isinstance(d, dict) and d.get("ok"):
            return d
        return {"enabled": False, "reason": (d or {}).get("error")
                or f"could not check image support (http {status})"}

    def upload_attachment(self, pane_id: str, data: bytes, name: str = "screenshot.png",
                          gesture: str = "") -> tuple[bool, dict]:
        """Store one image in the pane's draft (POST /api/heads/sessions/<id>/attachments,
        which delegates to the attachment store the Live composer uses). Never types into
        the pane.
        Returns (ok, {id, thumbnail_url, width, height, …} or {error})."""
        boundary = "----station" + uuid.uuid4().hex
        safe = re.sub(r'[\r\n"\\]', "_", name or "screenshot.png")[:80]
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; "
                f"filename=\"{safe}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
                ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
        q = urllib.parse.urlencode({"surface": "station", "gesture": gesture or ""})
        req = urllib.request.Request(
            f"{self.base}{session_route(pane_id, 'attachments')}?{q}",
            data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                d = json.loads(r.read().decode() or "{}")
        except HTTPError as e:
            try:
                d = json.loads(e.read().decode() or "{}")
            except Exception:
                d = {"ok": False, "error": f"upload failed ({e.code})"}
            return False, {"error": str(d.get("error") or f"upload failed ({e.code})")}
        except Exception as e:
            return False, {"error": f"upload failed: {e}"}
        atts = d.get("attachments") or [] if isinstance(d, dict) else []
        if d.get("ok") and atts:
            return True, atts[0]
        return False, {"error": str(d.get("error") or "upload failed")}

    def discard_attachment(self, pane_id: str, att_id: str) -> bool:
        status, _ = self._req("DELETE", session_route(pane_id, "attachments/"
                                                      + quote(str(att_id), safe="")), timeout=8)
        return status == 200

    # ------------------------------------------------------- guarded send
    def send_turn(self, pane_id: str, text: str, require_clear: bool = True,
                  composer_ack: str | None = None,
                  attachment_ids: list | None = None) -> SendResult:
        """ONE call {text, enter:true} — the text→settle→Enter ordering lives
        server-side; the response carries the committed ledger event.

        require_clear (card C): the server places the message only into an EMPTY
        terminal line and holds terminal keystrokes while it does; an unsent
        draft there refuses the send (409 draft_conflict) instead of being
        joined to it.

        attachment_ids: an IMAGE TURN — the server types the stored images'
        paths with ``text`` as the caption (the client never sends a path). Its
        committed event is the whole typed line, so the commit identity below is
        exactly as for a text turn."""
        payload = {"pane_id": pane_id, "guard_approval": True,
                   "text": text, "enter": True}
        if require_clear:
            payload["require_empty_composer"] = True
        if composer_ack is not None:
            # the operator confirmed EXACTLY this visible input-box text is not a draft
            payload["composer_ack"] = composer_ack
        if attachment_ids:
            payload["attachment_ids"] = list(attachment_ids)
        status, d = self._req("POST", session_route(pane_id, "send"), payload, timeout=25)
        if attachment_ids and d.get("image_turn_refused"):
            return SendResult(False, error=str(d.get("error") or "the image turn was refused"))
        approval = bool(d.get("hermes_approval"))
        if status == 409 and approval and not d.get("ok"):
            return SendResult(False, hermes_approval=True,
                              error="Hermes is waiting for your approval in the pane")
        if d.get("draft_conflict"):
            return SendResult(False, delivered=bool(d.get("sent")),
                              error=str(d.get("error") or "the terminal has an unsent draft"),
                              conflict=dict(d))
        if status == 200 and d.get("ok"):
            if d.get("submitted") is False:
                return SendResult(
                    False, delivered=bool(d.get("sent") or d.get("delivered")),
                    error="NOT SUBMITTED — " + str(d.get("submit_error") or
                          "no evidence the message entered the session"))
            commit = None
            mixed = None
            for ev in (d.get("input_events") or []):
                if ev and ev.get("mixed") and str(ev.get("text") or "").strip():
                    mixed = ev
                    continue
                if (ev and not ev.get("mixed")
                        and ev.get("seq") is not None
                        and ev.get("at") is not None
                        and str(ev.get("text") or "").strip()):
                    commit = {"seq": ev.get("seq"), "text": str(ev.get("text")),
                              "at": ev.get("at")}
            if commit is None and mixed is not None:
                # A committed event DOES exist — it is just not only yours. Say that,
                # instead of claiming there was no identity (2026-10-24 incident).
                srcs = ", ".join(str(x) for x in (mixed.get("sources") or [])) or "several writers"
                return SendResult(
                    False, delivered=True, mixed=True,
                    error=("your words were joined to text already in the terminal line "
                           f"and submitted together as one message (#{mixed.get('seq')}: "
                           f"“{str(mixed.get('text'))[:80]}”, from {srcs}). It is not "
                           "treated as your turn, so its reply is not spoken automatically "
                           "— use 🔊 Listen on it"))
            if commit is None:
                return SendResult(
                    False, delivered=True,
                    error="sent to terminal, but no committed text identity was "
                          "returned — automatic speech stays off; check the pane")
            if approval and d.get("delivered", True):
                return SendResult(True, delivered=True, hermes_approval=True,
                                  commit=commit,
                                  error="approval appeared before the write completed")
            refused = d.get("refused") or d.get("transcript_refused")
            notice = "sent ✓" if not refused else f"sent (part refused: {refused})"
            return SendResult(True, delivered=True, commit=commit, notice=notice)
        return SendResult(False, error=str(d.get("error") or f"send failed {status}"))

    def answer_key(self, pane_id: str, key: str, resume_work: bool = False) -> SendResult:
        status, d = self._req("POST", session_route(pane_id, "send"),
                              {"pane_id": pane_id, "guard_approval": True,
                               "key": key, "resume_work": resume_work}, timeout=15)
        approval = bool(d.get("hermes_approval"))
        if status == 409 and approval and not d.get("ok"):
            return SendResult(False, hermes_approval=True,
                              error="Hermes approval pending — answer it in the pane")
        return SendResult(status == 200 and bool(d.get("ok")),
                          error=str(d.get("error") or ""))

    def stop_pane(self, pane_id: str, hard: bool = False) -> SendResult:
        """The REAL stop door (app.js 6317-6323, /api/pane/<id>/stop behind
        /api/heads/sessions/<id>/stop): the server re-reads the pane,
        refuses unless it is still a live talk target in PROCESSING, and sends
        Escape (soft) or Ctrl-C (hard) atomically. 409 = refused."""
        status, d = self._req("POST", session_route(pane_id, "stop"),
                              {"pane_id": pane_id, "hard": bool(hard)}, timeout=15)
        if status == 409:
            return SendResult(False, delivered=bool(d.get("stopped")),
                              error=str(d.get("error") or "stop refused"))
        return SendResult(status == 200 and bool(d.get("ok")),
                          delivered=bool(d.get("stopped")),
                          error=str(d.get("error") or ""))

    def send_keys(self, pane_id: str, keys: list[str]) -> SendResult:
        status, d = self._req("POST", session_route(pane_id, "send"),
                              {"pane_id": pane_id, "guard_approval": True,
                               "keys": keys}, timeout=15)
        approval = bool(d.get("hermes_approval"))
        if status == 409 and approval and not d.get("ok"):
            return SendResult(False, hermes_approval=True,
                              error="Hermes approval pending — answer it in the pane")
        return SendResult(status == 200 and bool(d.get("ok")),
                          error=str(d.get("error") or ""))

    # ------------------------------------------------------ reply reads
    def input_log(self, pane_id: str, after: int = 0) -> dict:
        """Committed human input for the pane after ledger seq `after`
        (GET /api/heads/sessions/<id>/inputs). {"error"} when it cannot be
        read — never an empty answer that looks complete."""
        status, d = self._req("GET", session_route(pane_id, "inputs") + f"?after={int(after)}",
                              timeout=6)
        if status == 200 and isinstance(d, dict) and d.get("ok"):
            return d
        return {"error": (d or {}).get("error") or f"http {status}"}

    def latest_reply(self, pane_id: str) -> dict:
        status, d = self._req("GET", session_route(pane_id, "reply"), timeout=12)
        if status == 200 and isinstance(d, dict):
            return d if d.get("ok", True) else {"error": d.get("error")}
        return {"error": f"http {status}"}


def now_epoch() -> float:
    return time.time()

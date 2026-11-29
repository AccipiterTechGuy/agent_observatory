"""Single-instance activation: launch intents, the hologramchat:// URL and IPC.

A second `heads` launch never starts a second presentation, microphone
or hotkey grab. When the instance lock is held it hands its INTENT to the
running instance over a user-only unix socket and exits:

    heads                             -> "present"  (raise whatever is showing)
    heads --station                   -> "station"  (switch that instance to Station)
    heads --heads                     -> "heads"
    heads --activate-url URL          -> parsed by parse_activation_url()

The browser reaches the app only through the registered `x-scheme-handler/
hologramchat` desktop entry, which runs the launcher with `--activate-url %u`.
That URL is untrusted input: exactly two targets are accepted, with one
optional `nonce` (a short token the Observatory tab uses to confirm that THIS
click really activated the app). Anything else is refused before any window,
socket or audio work happens. There is no shell, no path and no free-form
argument anywhere in this path.
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import stat
import time
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("heads.ipc")

SCHEME = "hologramchat"
COMMANDS = ("present", "station", "heads", "status")
URL_TARGETS = ("station", "heads")
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
MAX_URL = 256
MAX_LINE = 1024


class ActivationError(ValueError):
    pass


def parse_activation_url(url: str) -> dict:
    """`hologramchat://station?nonce=abc123` -> {"cmd": "station", "nonce": "abc123"}.

    Accepts `hologramchat://station`, `hologramchat://station/`,
    `hologramchat:station` and the same for `heads`. Refuses every other
    scheme/target, credentials, ports, fragments, unknown or repeated query keys
    and malformed nonces."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise ActivationError("activation URL missing or too long")
    if any(ord(c) < 0x21 or ord(c) > 0x7e for c in url):
        raise ActivationError("activation URL has whitespace or non-ASCII characters")
    parts = urlsplit(url)
    if parts.scheme.lower() != SCHEME:
        raise ActivationError(f"not a {SCHEME}: URL")
    if parts.fragment:
        raise ActivationError("activation URL must not carry a fragment")
    if parts.netloc:
        if "@" in parts.netloc or ":" in parts.netloc:
            raise ActivationError("activation URL must not carry credentials or a port")
        target = parts.netloc.lower()
        if parts.path not in ("", "/"):
            raise ActivationError("activation URL has an unexpected path")
    else:
        target = parts.path.strip("/").lower()
    if target not in URL_TARGETS:
        raise ActivationError(f"unknown activation target {target!r}")
    out = {"cmd": target}
    if parts.query:
        q = parse_qs(parts.query, keep_blank_values=True, strict_parsing=False)
        if set(q) - {"nonce"}:
            raise ActivationError("activation URL has unknown parameters")
        vals = q.get("nonce") or []
        if len(vals) != 1 or not NONCE_RE.match(vals[0]):
            raise ActivationError("activation nonce is malformed")
        out["nonce"] = vals[0]
    return out


def validate_request(req) -> dict:
    """IPC request -> normalized {"cmd", "nonce"?, "source"}. Raises on anything else."""
    if not isinstance(req, dict):
        raise ActivationError("request must be a JSON object")
    if set(req) - {"cmd", "nonce", "source"}:
        raise ActivationError("request has unknown fields")
    cmd = req.get("cmd")
    if cmd not in COMMANDS:
        raise ActivationError(f"unknown command {cmd!r}")
    out = {"cmd": cmd, "source": "ipc"}
    src = req.get("source")
    if src is not None:
        if src not in ("launcher", "url", "cli"):
            raise ActivationError("unknown request source")
        out["source"] = src
    nonce = req.get("nonce")
    if nonce is not None:
        if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
            raise ActivationError("nonce is malformed")
        out["nonce"] = nonce
    return out


def socket_path(state_dir: str) -> str:
    return os.path.join(state_dir, "control.sock")


# ------------------------------------------------------------------ client
def send_request(path: str, req: dict, timeout: float = 4.0) -> dict:
    """One request, one JSON line reply. Raises OSError when nobody listens."""
    validate_request(req)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        try:
            s.sendall((json.dumps(req) + "\n").encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            # The server may answer and hang up before reading (the Mac bridge's "peer
            # refused" does): its reply is already queued here, so read it below rather
            # than reporting a broken pipe.
            pass
        buf = b""
        while b"\n" not in buf and len(buf) < 65536:
            try:
                chunk = s.recv(4096)
            except ConnectionResetError:
                break
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    line = buf.split(b"\n", 1)[0]
    try:
        return json.loads(line.decode("utf-8") or "{}")
    except ValueError:
        return {"ok": False, "error": "unreadable reply"}


# ------------------------------------------------------------------ server
class ControlServer:
    """GLib-integrated unix socket server. Each connection is read on the GTK
    main loop (requests are tiny), validated, handed to `handler(req) -> dict`
    and answered with one JSON line. The socket lives in the user's private
    state dir and is chmod 0600; peers with another uid are refused."""

    def __init__(self, path: str, handler):
        self.path = path
        self.handler = handler
        self._sock = None
        self._watch = 0

    def start(self) -> bool:
        from gi.repository import GLib
        try:
            if os.path.exists(self.path):
                # we hold the instance lock, so a leftover socket is stale
                os.unlink(self.path)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old = os.umask(0o177)
            try:
                s.bind(self.path)
            finally:
                os.umask(old)
            os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
            s.listen(4)
            s.setblocking(False)
        except OSError:
            log.exception("control socket unavailable at %s", self.path)
            return False
        self._sock = s
        self._watch = GLib.io_add_watch(s.fileno(), GLib.PRIORITY_DEFAULT,
                                        GLib.IO_IN, self._on_accept)
        log.info("control socket listening at %s", self.path)
        return True

    def _peer_ok(self, conn) -> bool:
        try:
            import struct
            creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                    struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", creds)
            return uid == os.getuid()
        except (OSError, AttributeError):
            # AttributeError: no SO_PEERCRED (it is Linux-only — macOS has LOCAL_PEERCRED):
            # the caller cannot be identified, so the request is refused (fail closed).
            return False

    def _on_accept(self, _fd, _cond):
        try:
            conn, _ = self._sock.accept()
        except (BlockingIOError, OSError):
            return True
        try:
            conn.settimeout(1.0)
            if not self._peer_ok(conn):
                conn.sendall(b'{"ok": false, "error": "peer refused"}\n')
                return True
            buf = b""
            deadline = time.monotonic() + 1.0
            while b"\n" not in buf and len(buf) <= MAX_LINE and time.monotonic() < deadline:
                chunk = conn.recv(512)
                if not chunk:
                    break
                buf += chunk
            reply = self.dispatch(buf.split(b"\n", 1)[0])
            conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
        except OSError:
            log.debug("control connection failed", exc_info=True)
        finally:
            try:
                conn.close()
            except OSError:
                pass
        return True

    def dispatch(self, raw: bytes) -> dict:
        if len(raw) > MAX_LINE:
            return {"ok": False, "error": "request too long"}
        try:
            req = validate_request(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError) as e:
            log.warning("control request refused: %s", e)
            return {"ok": False, "error": str(e)[:200]}
        try:
            return self.handler(req)
        except Exception as e:
            log.exception("control request %s failed", req.get("cmd"))
            return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}

    def stop(self):
        from gi.repository import GLib
        if self._watch:
            GLib.source_remove(self._watch)
            self._watch = 0
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        try:
            os.unlink(self.path)
        except OSError:
            pass

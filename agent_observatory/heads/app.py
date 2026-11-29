"""The Observatory's floating heads (HologramChat) — application entry.

Launch (from the repo, no installed copy):
    agent_observatory/bin/heads                 # the launcher (system python, PYTHONPATH=agent_observatory)
    agent_observatory/bin/heads restart         # pick up a code change: stop + start this checkout
    cd agent_observatory && /usr/bin/python3 -m heads

Behavior: single instance (abstract lock file under XDG state — prevents the
duplicate microphones/overlays/hotkey grabs the card forbids), one floating
head per visible lane, clean SIGTERM quit.

Presentation intent (exactly one presentation is active at a time):
    heads                     head mode (normal launcher)
    heads --station           Station mode (HologramChat window)
    heads --activate-url U    hologramchat://station|heads (browser tab)
A second launch never starts a second instance: it hands the intent to the
running one over the user-only control socket (see ipc.py) and exits 0 once
that instance confirmed the switch.
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


class SingleInstance:
    """flock on <state_dir>/instance.lock (config.state_dir())."""

    def __init__(self, path: str):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        import fcntl   # POSIX-only, imported where used (tests/test_platform_import_isolation.py)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.seek(0)
            holder = fh.read().strip()
            fh.close()
            if holder and not _pid_alive(int(holder) if holder.isdigit() else 0):
                # stale holder without a live process: reclaim once
                try:
                    os.unlink(self.path)
                except OSError:
                    pass
                if not getattr(self, "_retried", False):
                    self._retried = True
                    return self.acquire()
            self.reason = f"another Head Station instance is running (pid {holder or '?'})"
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return True


def _hand_off(intent: dict, sdir: str, reason: str, log) -> int:
    """The instance lock is held: deliver the intent to that instance instead
    of starting a second one. Exit 0 only when it confirmed the request."""
    from . import ipc
    path = ipc.socket_path(sdir)
    last = None
    for attempt in range(6):          # a just-started instance may not listen yet
        try:
            reply = ipc.send_request(path, intent)
        except OSError as e:
            last = e
            time.sleep(0.5)
            continue
        if reply.get("ok"):
            log.info("handed %s to running instance pid=%s (mode now %s)",
                     intent.get("cmd"), reply.get("pid"), reply.get("mode"))
            print(f"heads: running instance (pid {reply.get('pid')}) is now in "
                  f"{reply.get('mode')} mode")
            return 0
        print(f"heads: running instance refused {intent.get('cmd')}: "
              f"{reply.get('error')}", file=sys.stderr)
        return 5
    log.error("refusing to start: %s; control socket unreachable (%s)", reason, last)
    print(f"heads: {reason}; its control socket did not answer ({last})",
          file=sys.stderr)
    return 3


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="heads", description=__doc__)
    ap.add_argument("--config", default=None, help="override config.json path (QA)")
    ap.add_argument("--run-seconds", type=float, default=0,
                    help="exit after N seconds (QA harness)")
    ap.add_argument("--verbose", "-v", action="count", default=0)
    ap.add_argument("--selftest", action="store_true", help="run pure checks and exit")
    grp = ap.add_mutually_exclusive_group()
    grp.add_argument("--station", action="store_true",
                     help="start in (or switch the running instance to) Station mode")
    grp.add_argument("--heads", action="store_true",
                     help="start in (or switch the running instance to) head mode")
    grp.add_argument("--activate-url", default=None, metavar="URL",
                     help="hologramchat://station or hologramchat://heads "
                          "(registered browser link handler)")
    args = ap.parse_args(argv)

    if args.selftest:
        from .selftest import run_selftest
        return run_selftest()

    from . import ipc
    intent = {"cmd": "present", "source": "launcher"}
    if args.station:
        intent = {"cmd": "station", "source": "cli"}
    elif args.heads:
        intent = {"cmd": "heads", "source": "cli"}
    elif args.activate_url is not None:
        try:
            intent = {**ipc.parse_activation_url(args.activate_url), "source": "url"}
        except ipc.ActivationError as e:
            print(f"heads: refused activation URL: {e}", file=sys.stderr)
            return 2

    from .config import Config, config_path, log_path, state_dir
    os.makedirs(state_dir(), exist_ok=True)
    log = logging.getLogger("heads")
    log.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    fh = logging.FileHandler(log_path())
    fh.setFormatter(fmt)
    log.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(sh)

    if os.environ.get("XDG_SESSION_TYPE") == "wayland" or (
            os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY")):
        print("heads: X11 required (transparency/input-shape/hotkey grabs "
              "are X11 semantics). Log out as 'Cinnamon' on this host.", file=sys.stderr)
        return 78

    lock = SingleInstance(os.path.join(state_dir(), "instance.lock"))
    if not lock.acquire():
        return _hand_off(intent, state_dir(), getattr(lock, "reason", "locked"), log)

    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk

    try:
        # the panel/Alt-Tab icon: the LumenCore face, not the theme's fallback gear
        from .autostart import ICON_FILE
        Gtk.Window.set_default_icon_from_file(ICON_FILE)
    except Exception:
        log.debug("window icon not set", exc_info=True)

    cfg = Config(args.config or config_path())
    from .controller import StationController
    from .overlay import HeadOverlay

    controller = StationController(cfg)

    # ---- M2 wiring: native audio + session client + voice flow (ONE of each)
    try:
        from .session import TalkClient
        from .audio import AudioEngine
        from .voice_loop import VoiceFlow
        controller.client = TalkClient(cfg)
        audio_engine = AudioEngine(controller, cfg)
        controller.audio = audio_engine
        controller.flow = VoiceFlow(controller, controller.client,
                                    audio_engine, cfg)
        # card §2: a refused/dead input must be READABLE, not just a red button
        audio_engine.on_error = lambda lid, code, msg: (
            controller.note_error_line(lid, code, msg), controller.refresh_views())
    except Exception:
        log.exception("audio/session init failed — continuing visuals-only")
        controller.audio = None

    # ---- M3 wiring: global keyboard controls (Deliverable B)
    if controller.audio is not None:
        try:
            from .hotkeys import HotkeyManager
            controller.hotkeys = HotkeyManager(controller, cfg)
            controller.hotkeys.apply_all()
        except Exception:
            log.exception("hotkey manager unavailable (bindings stay usable via buttons)")
            controller.hotkeys = None

    display = Gdk.Display.get_default()
    if display is None:
        log.error("no X11 display; the floating head needs the desktop session")
        return 4

    def on_monitors_changed(*a):
        for ov in list(controller.overlays.values()):
            ov.reclamp_into_workarea()
    # GTK3: the monitor list change signal lives on GdkScreen
    display.get_default_screen().connect("monitors-changed", on_monitors_changed)

    if not any(lc.get("visible") for lc in cfg.data["lanes"].values()):
        # never launch headless-invisible: default one head (card A.1)
        cfg.lane("cli")["visible"] = True
        cfg.save()
    if intent["cmd"] != "station":
        for lane_id, lane_cfg in cfg.data["lanes"].items():
            if lane_cfg.get("visible"):
                ov = HeadOverlay(lane_id, controller, cfg)
                controller.attach_overlay(lane_id, ov)

    controller.start_feed()

    server = ipc.ControlServer(ipc.socket_path(state_dir()), controller.handle_ipc)
    if server.start():
        controller.ipc = server
    if intent["cmd"] == "station":
        controller.enter_station(intent["source"], intent.get("nonce", ""))
    else:
        controller.enter_heads(intent["source"], intent.get("nonce", ""))

    def force_exit(reason: str):
        """Last resort: if the main loop is blocked (a stalled GStreamer state
        change, a hung WebKit view) the process must still die, because exiting
        releases the microphone/outputs at the sound server and stops the
        hotkey grabs. Never let a stuck loop mean a stuck recording."""
        def run():
            log.error("graceful quit did not complete (%s) — forcing exit", reason)
            try:
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(124)
        t = threading.Timer(6.0, run)
        t.daemon = True
        t.start()
        return t

    def on_sig(signum, frame):
        log.info("signal %s received — quitting", signum)
        try:
            GLib.idle_add(controller.quit)
        except Exception:
            log.exception("idle_add(quit) failed")
        force_exit(f"signal {signum}")
    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)

    if args.run_seconds > 0:
        GLib.timeout_add(int(args.run_seconds * 1000), controller.quit)

    log.info("heads started pid=%s lanes=%s package=%s", os.getpid(),
             list(controller.overlays), os.path.dirname(os.path.abspath(__file__)))
    Gtk.main()
    log.info("heads stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

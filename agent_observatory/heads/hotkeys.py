"""Global keyboard controls (Deliverable B).

Registration + conflict detection: Keybinder3 (`bind` returns False when the
accelerator is already owned by the desktop/app — nothing is clobbered and the
previous usable binding is kept).

Push-to-talk hold semantics: Keybinder fires on key-down (including X
autorepeat); the END of a hold is decided by POLLING THE PHYSICAL KEYBOARD
STATE (`query_keymap` on a private connection) every 30 ms while held — a
lost-release event is physically impossible to mis-handle, releasing a
modifier counts as release, and autorepeat can never double-trigger. No
global key logging exists: while NOT holding a PTT session this module reads
no keyboard state at all, and while holding it queries the bitmap but never
inspects or records event content.

Autorepeat guard: presses inside 500 ms of the down are ignored. Watchdog: a
hold can never exceed the operator's "Longest single message" (Settings; an
explicit `max_hold_s` overrides it); it force-ends with an error status and
stays disarmed until the physical shortcut is released.
Unbind/rebind releases old grabs before binding new ones.
"""
from __future__ import annotations

import logging
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Keybinder", "3.0")
from gi.repository import Gdk, GLib, Gtk, Keybinder  # noqa: E402

from Xlib import display as xdisplay  # noqa: E402

log = logging.getLogger("heads.hotkeys")

MOD_KEYS = {
    "shift": ("Shift_L", "Shift_R"),
    "control": ("Control_L", "Control_R"),
    "mod1": ("Alt_L", "Alt_R"),          # gtk ALT / mod1
    "meta": ("Meta_L", "Meta_R"),
    "hyper": ("Hyper_L", "Hyper_R"),
    "super": ("Super_L", "Super_R"),
}

# Every modifier Gtk.accelerator_parse() accepts AND that release tracking can
# therefore honour. Anything else (Mod2..Mod5, Lock, button masks) is refused
# with a message instead of being silently dropped from the spec — d71da0b
# parsed `<Super>p` to `mods: []`, so releasing Super ended nothing (card §5b).
_TRACKED_MODS = {
    "shift": Gdk.ModifierType.SHIFT_MASK,
    "control": Gdk.ModifierType.CONTROL_MASK,
    "mod1": Gdk.ModifierType.MOD1_MASK,
    "meta": Gdk.ModifierType.META_MASK,
    "hyper": Gdk.ModifierType.HYPER_MASK,
    "super": Gdk.ModifierType.SUPER_MASK,
}
# raw modmap modifiers we cannot map to a physical key with certainty
_RAW_MODS = ((Gdk.ModifierType.MOD2_MASK, "Mod2"),
             (Gdk.ModifierType.MOD3_MASK, "Mod3"),
             (Gdk.ModifierType.MOD4_MASK, "Mod4"),
             (Gdk.ModifierType.MOD5_MASK, "Mod5"),
             (Gdk.ModifierType.LOCK_MASK, "Lock/CapsLock"))


class HotkeyManager:
    def __init__(self, controller, cfg, on_status=None):
        self.ctrl = controller
        self.cfg = cfg
        self.on_status = on_status or (lambda k, msg: None)
        Keybinder.init()
        self._xd = xdisplay.Display()
        self._bound = {}        # name -> accel actually registered
        self._failed = {}       # name -> error text
        self._held = None       # dict(name,lane,keycode,mods,started)
        self._channel_held = None  # one toggle per physical channel-key press
        # name -> monotonic time: a hold that THIS module ended (rebind while
        # held) must not be immediately reopened by the key's own autorepeat
        self._await_release = {}
        self._await_poll_srcs = {}  # name -> GLib source watching for real key-up
        self._last_press_at = 0.0
        self._poll_src = None
        self._channel_poll_src = None
        self.status = {}        # name -> {"accel","registered","error","tracked"}
        # None: follow Settings → Longest single message (it was a fixed 15 s,
        # which cut a long hold-to-talk message off — 2026-10-25)
        self.max_hold_s = None

    # ------------------------------------------------------------------ keys
    def _display(self):
        """The X connection used for keysym lookups + the physical-key bitmap
        poll. Created lazily so a manager built without __init__ (tests) or a
        temporarily unreadable display can never take the app down; parse
        failures then surface as an honest refusal that keeps the live binding."""
        d = getattr(self, "_xd", None)
        if d is None:
            try:
                d = self._xd = xdisplay.Display()
            except Exception:
                return None
        return d

    def _keycode_of(self, keysym_name: str) -> int:
        from Xlib import XK
        d = self._display()
        if d is None:
            return 0
        ks = getattr(XK, "XK_" + keysym_name, 0)
        if not ks:
            ks = XK.string_to_keysym(keysym_name)
        return d.keysym_to_keycode(ks) if ks else 0

    def parse_binding(self, accel: str):
        """(spec, error) for an accelerator string. `spec.mods` lists EVERY
        modifier the string carries that can be release-tracked; a modifier the
        editor accepts but X cannot resolve to a physical key is an ERROR, never
        a silently dropped flag. Super/Meta/Hyper are checked through the
        physical keyboard bitmap (X11 reports them as layout-dependent modmap
        bits), which is exactly why they must be resolved to keycodes here."""
        keyval, mods = Gtk.accelerator_parse(accel or "")
        if not keyval:
            return None, f"{accel!r} is not a usable accelerator"
        d = self._display()
        if d is None:
            return None, "no X display is readable, so key releases cannot be tracked"
        keycode = d.keysym_to_keycode(keyval)
        if not keycode:
            return None, f"no physical key for " \
                         f"{Gtk.accelerator_get_label(keyval, mods)!r}"
        label = Gtk.accelerator_get_label(keyval, mods)
        mod_names, missing = [], []
        for name, flag in _TRACKED_MODS.items():
            if int(mods) & int(flag):
                if any(self._keycode_of(k) for k in MOD_KEYS[name]):
                    mod_names.append(name)
                else:
                    missing.append(name)
        if missing:
            return None, ("this desktop has no " + "/".join(missing)
                          + " key to track — use Ctrl/Shift/Alt/Super instead")
        raw = []
        for bit, nm in _RAW_MODS:
            if not (int(mods) & int(bit)):
                continue
            # a WM that maps Super onto Mod4 is normal and stays trackable
            # through the physical Super_L/Super_R keysyms
            if nm == "Mod4" and "super" in mod_names:
                continue
            raw.append(nm)
        if raw:
            return None, ("release cannot be tracked for " + ", ".join(sorted(set(raw)))
                          + " — use Ctrl/Shift/Alt/Super/Meta/Hyper instead")
        return {"keycode": keycode, "mods": sorted(set(mod_names)),
                "mod_mask": int(mods), "label": label,
                "tracked": "/".join(sorted(set(mod_names))) or "key only"}, ""

    def _parse(self, accel: str):
        spec, _err = self.parse_binding(accel)
        return spec

    def _state_bits(self):
        d = self._display()
        if d is None:
            return []
        try:
            return d.query_keymap()
        except Exception:
            return []

    def _key_down(self, bits, keycode) -> bool:
        if not keycode:
            return False
        byte, bit = divmod(keycode, 8)
        if byte >= len(bits):
            return False
        return bool(bits[byte] & (1 << bit))

    def _combo_down(self, spec) -> bool:
        bits = self._state_bits()
        if not bits:
            # No keyboard bitmap this tick (X hiccup): report STILL HELD. A
            # phantom release would cut a real hold short; the 15 s cap bounds
            # the other direction.
            return True
        if not self._key_down(bits, spec["keycode"]):
            return False
        for mod in spec["mods"]:
            codes = [self._keycode_of(n) for n in MOD_KEYS.get(mod, ())]
            if not any(self._key_down(bits, c) for c in codes):
                return False
        return True

    def _set_release_latch(self, name: str, held: dict):
        """Keep a shortcut disarmed until its original physical combo is up.

        The release poll continues after a forced watchdog release or rebind.
        That matters because the next Keybinder callback is delivered after a
        new key-down, when querying the bitmap alone cannot distinguish that
        fresh press from the old hold. An unreadable keymap remains fail-closed.
        """
        self._await_release[name] = time.monotonic()
        self._await_spec = dict(held or {})
        sources = getattr(self, "_await_poll_srcs", None)
        if sources is None:
            sources = self._await_poll_srcs = {}
        if name not in sources:
            sources[name] = GLib.timeout_add(
                30, lambda n=name: self._poll_await_release(n))

    def _clear_release_latch(self, name: str, remove_source: bool = True):
        self._await_release.pop(name, None)
        pending = getattr(self, "_await_spec", None)
        if isinstance(pending, dict) and pending.get("name") == name:
            self._await_spec = None
        sources = getattr(self, "_await_poll_srcs", None)
        source = sources.pop(name, None) if sources is not None else None
        if remove_source and source:
            try:
                GLib.source_remove(source)
            except Exception:
                pass

    def _poll_await_release(self, name: str):
        """Clear a forced-end/rebind latch only after physical key-up."""
        if not getattr(self, "_await_release", {}).get(name):
            self._clear_release_latch(name, remove_source=False)
            return False
        pending = getattr(self, "_await_spec", None)
        spec = (pending.get("spec") if isinstance(pending, dict)
                and pending.get("name") == name else None)
        if spec is None:
            hc = (self.cfg.get("hotkeys", {}).get(name) or {})
            spec = self._parse(hc.get("accel") or "")
        if not spec or self._combo_down(spec):
            # Missing/unreadable state cannot prove key-up; stay disarmed.
            return True
        self._clear_release_latch(name, remove_source=False)
        return False

    # ------------------------------------------------------------ resolution
    def _target_lane(self, name: str) -> str:
        want = (self.cfg["hotkeys"].get(name) or {}).get("target", "active")
        if want in ("cli", "local_llm"):
            return want
        # "active": the lane the operator last touched; fall back to cli
        return getattr(self.ctrl, "last_lane_touched", None) or "cli"

    # -------------------------------------------------------------- actions
    def apply_all(self):
        for name in ("ptt", "channel"):
            self.rebind(name)

    def rebind(self, name: str, accel: str | None = None,
               enabled: bool | None = None) -> dict:
        """Apply a new binding WITHOUT ever ending up with no usable binding:
        the NEW accelerator is probed FIRST; only after it binds do we release
        the old grab. On conflict the previous registration stays live and the
        config value is rolled back to it (card B: 'retain a usable previous
        binding' — AU rework-#1 defect 2)."""
        hc = self.cfg["hotkeys"].setdefault(name, {})
        old_accel = self._bound.get(name)
        # REBIND WHILE HELD (card §5): if a keyboard hold for THIS binding is
        # live, end it once on the lane that started it before touching grabs —
        # an orphaned 'recording' whose release spec no longer exists would be
        # a stuck microphone.
        held = getattr(self, "_held", None)
        if held and held.get("name") == name:
            held_lane = held["lane"]
            self._held = None
            if self._poll_src:
                try:
                    GLib.source_remove(self._poll_src)
                except Exception:
                    pass
                self._poll_src = None
            try:
                self.ctrl.ptt_up(held_lane)
            except Exception:
                pass
            # The physical key is usually STILL down (that is what "while held"
            # means) and X autorepeats the grab. Without this, the very next
            # repeat starts a brand-new recording the operator never asked for.
            self._set_release_latch(name, held)
            self.on_status(name, f"{name} rebound while held — the hold ended "
                                 f"on the {held_lane} head first; release the key "
                                 f"to start a new one")
        channel_held = getattr(self, "_channel_held", None)
        if name == "channel" and channel_held:
            self._channel_held = None
            if self._channel_poll_src:
                try:
                    GLib.source_remove(self._channel_poll_src)
                except Exception:
                    pass
                self._channel_poll_src = None
            self._set_release_latch(name, channel_held)
            self.on_status(name, "channel hotkey rebound while held — release the key "
                                 "before the new binding can toggle again")
        if accel is not None:
            hc["accel"] = accel
        if enabled is not None:
            hc["enabled"] = bool(enabled)
        want = (hc.get("accel") or "").strip()
        on = bool(hc.get("enabled", True))
        self.status[name] = {"accel": want, "registered": False, "error": ""}

        if not on or not want:
            if name in self._bound:
                try:
                    Keybinder.unbind(self._bound.pop(name))
                except Exception:
                    pass
            self.status[name]["accel"] = want if on else ""
            self.on_status(name, f"{name} hotkey off")
            return self.status[name]

        # VALIDATE FIRST (card §5b): an accelerator whose modifiers the release
        # poller cannot honour is refused with a reason and the live binding is
        # kept — never a shortcut that fires on key-down and hangs forever.
        spec, perr = self.parse_binding(want)
        if spec is None:
            self.status[name]["error"] = (perr or "not a usable binding") + \
                " — kept " + (old_accel or "the buttons only")
            self.status[name]["accel"] = old_accel or ""
            hc["accel"] = old_accel or ""
            try:
                self.cfg.save()
            except Exception:
                pass
            self.on_status(name, self.status[name]["error"])
            log.warning("hotkey %s refused: %s", name, perr)
            return self.status[name]
        self.status[name]["tracked"] = "/".join(spec["mods"]) or "key only"

        if old_accel == want:            # re-apply of the live binding
            self.status[name]["registered"] = True
            self.on_status(name, f"{name}: {want} registered")
            return self.status[name]

        try:
            ok = Keybinder.bind(want, lambda a: self._on_press(name))
        except Exception as e:
            ok = False
            self.status[name]["error"] = str(e)
        if not ok:
            # rollback: keep the old grab, restore the old accel into config
            self.status[name]["error"] = (
                f"{want} is already taken by the desktop or another app — kept "
                f"{old_accel or 'the buttons only'}; pick a different binding")
            self.status[name]["accel"] = old_accel or ""
            hc["accel"] = old_accel or ""
            try:
                self.cfg.save()
            except Exception:
                pass
            self.on_status(name, self.status[name]["error"])
            log.warning("hotkey %s bind failed for %s (kept %s)", name, want, old_accel)
            return self.status[name]

        if name in self._bound:          # new grab owns: NOW release the old
            try:
                Keybinder.unbind(self._bound[name])
            except Exception:
                pass
        self._bound[name] = want
        self.status[name]["registered"] = True
        log.info("hotkey %s registered: %s", name, want)
        self.on_status(name, f"{name}: {want} registered")
        return self.status[name]

    def _on_press(self, name: str):
        try:
            self._on_press_inner(name)
        except Exception as e:
            # never let a dispatch error vanish into a silent ungrabbed keypress
            log.exception("hotkey %s dispatch failed", name)
            self.on_status(name, f"{name} hotkey error: {e}")

    def _on_press_inner(self, name: str):
        hc = self.cfg["hotkeys"].get(name) or {}
        if not hc.get("enabled", True):
            return
        now = time.monotonic()
        if name == "channel" and getattr(self, "_channel_held", None):
            return                      # autorepeat/re-entry: exactly one toggle
        since = self._await_release.get(name)
        if since:
            pending = getattr(self, "_await_spec", None)
            spec_now = (pending.get("spec") if isinstance(pending, dict)
                        and pending.get("name") == name else None)
            spec_now = spec_now or self._parse(hc.get("accel") or "")
            # No age escape: the bitmap may still show the expired shortcut
            # held, or may be unreadable. Only a proven key-up can re-arm it.
            if not spec_now or self._combo_down(spec_now):
                return
            self._clear_release_latch(name)
        if name == "ptt":
            if self._held:
                return                      # autorepeat or re-entry: one hold
            if now - self._last_press_at < 0.5:
                return                      # repeat burst
            self._last_press_at = now
            lane = self._target_lane("ptt")
            if not self.ctrl.cfg.lane(lane).get("visible"):
                self.on_status("ptt", f"target head ({lane}) is hidden — "
                                      "nothing was grabbed")
                return
            spec = self._parse(hc.get("accel") or "")
            if not spec:
                self.on_status("ptt", f"{hc.get('accel')!r} has no usable binding — "
                                      "nothing was recorded")
                return
            self._held = {"name": name, "lane": lane, "spec": spec,
                          "t0": now}
            self.ctrl.ptt_down(lane, origin="key")
            self._poll_src = GLib.timeout_add(30, self._poll_release)
        else:
            if now - self._last_press_at < 0.5:
                return
            lane = self._target_lane("channel")
            if not self.ctrl.cfg.lane(lane).get("visible"):
                self.on_status("channel", f"target head ({lane}) is hidden")
                return
            spec = self._parse(hc.get("accel") or "")
            if not spec:
                self.on_status("channel", f"{hc.get('accel')!r} has no usable binding")
                return
            self._last_press_at = now
            self._channel_held = {"name": name, "lane": lane, "spec": spec,
                                  "t0": now}
            self.ctrl.channel_clicked(lane)
            self._channel_poll_src = GLib.timeout_add(30,
                                                       self._poll_channel_release)

    def _hold_limit_s(self) -> float:
        if self.max_hold_s:
            return float(self.max_hold_s)
        longest = getattr(getattr(self.ctrl, "audio", None), "_max_utterance_s", None)
        try:
            return float(longest()) if longest else 300.0
        except Exception:
            return 300.0

    def _poll_release(self):
        if not self._held:
            self._poll_src = None
            return False
        held = self._held
        still = self._combo_down(held["spec"])
        limit = self._hold_limit_s()
        expired = time.monotonic() - held["t0"] > limit
        if still and not expired:
            return True
        self._held = None
        self._poll_src = None
        if expired:
            self.on_status("ptt", f"hold exceeded {int(limit)} s (Settings → Longest single "
                                  "message) — sent as it is; release shortcut to re-arm")
        self.ctrl.ptt_up(held["lane"])
        if expired and still:
            self._set_release_latch("ptt", held)
        return False

    def _poll_channel_release(self):
        held = getattr(self, "_channel_held", None)
        if not held:
            self._channel_poll_src = None
            return False
        if self._combo_down(held["spec"]):
            return True
        self._channel_held = None
        self._channel_poll_src = None
        return False

    # ------------------------------------------------------------- lifecycle
    def pending_release_latch(self, name: str = "ptt") -> bool:
        """True while a re-opened hold is being suppressed after this module
        ended a hold early (watchdog / rebind while the key was still down)."""
        return bool(self._await_release.get(name))

    def shutdown(self):
        if self._held:
            lane = self._held["lane"]
            self._held = None
            if self._poll_src:
                try:
                    GLib.source_remove(self._poll_src)
                except Exception:
                    pass
                self._poll_src = None
            try:
                self.ctrl.ptt_up(lane)
            except Exception:
                pass
        if getattr(self, "_channel_held", None):
            self._channel_held = None
            if getattr(self, "_channel_poll_src", None):
                try:
                    GLib.source_remove(self._channel_poll_src)
                except Exception:
                    pass
                self._channel_poll_src = None
        sources = getattr(self, "_await_poll_srcs", {})
        for source in list(sources.values()):
            try:
                GLib.source_remove(source)
            except Exception:
                pass
        sources.clear()
        self._await_release.clear()
        self._await_spec = None
        for accel in self._bound.values():
            try:
                Keybinder.unbind(accel)
            except Exception:
                pass
        self._bound.clear()

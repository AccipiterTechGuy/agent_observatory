"""Audio device intelligence: friendly names, real types, safe selection.

Why this exists (card §2): the desktop app used to accept ANY pulse source name,
including the system default, and this host's default source is
`bluez_output.00_11_22_33_44_55.1.monitor` — the *monitor* (loopback) of the
Jabra Elite 85h **output**. Recording a monitor records computer playback, so
"push to talk" could have transcribed the agent's own voice instead of the
operator and still looked healthy. That is a product bug, not a user setup
problem, and hiding it by changing PipeWire/Bluetooth/OS defaults is forbidden.

Everything here is classification + policy over REAL device metadata (`pactl
list sources` properties: `device.class`, `media.class`, the "Monitor of Sink"
line, port `type:` and port availability). No guessing from name strings alone,
and no device/OS state is ever modified — this module only reads.

Policy (`choose_input`) returns an explicit state; the audio engine must refuse
to open a pipeline unless the state is usable, so the operator gets an
actionable "choose a microphone" instead of silent speaker capture:

  ok            a physical, connected input (microphone preferred, line honest)
  test_input    a monitor/loopback, only when the operator opted in explicitly
                (advanced/QA config) — always labelled TEST in the UI
  needs_setup   the current selection/default is a monitor, or the only inputs
                are unplugged ports: pick or plug in a microphone
  unavailable   the remembered selection disappeared (unplugged / profile gone)
  no_input      no input sources at all
"""
from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import asdict, dataclass, field

log = logging.getLogger("heads.devices")

KIND_MICROPHONE = "microphone"
KIND_LINE = "line-in"
KIND_MONITOR = "speaker-monitor"
KIND_LOOPBACK = "loopback"
KIND_VIRTUAL = "virtual"
KIND_UNKNOWN = "unknown"

STATE_OK = "ok"
STATE_TEST = "test_input"
STATE_SETUP = "needs_setup"
STATE_UNAVAILABLE = "unavailable"
STATE_NO_INPUT = "no_input"

_MIC_WORDS = ("microphone", "mic", "headset", "hands-free", "hfp", "speakers+mic")
_LINE_WORDS = ("line in", "line-in", "aux", "cd", "front panel")
_MONITOR_WORDS = ("monitor of", "loopback", "echo-cancel", "ec_output")

# pulse/pipewire port types that mean "this is a mic-ish analogue input"
_MIC_PORT_TYPES = ("mic", "mic boost", "headphone mic", "handset mic")
_LINE_PORT_TYPES = ("line", "aux", "digital", "iec958", "spdif", "adat", "aes")


@dataclass
class InputDevice:
    name: str
    description: str = ""
    kind: str = KIND_UNKNOWN
    is_monitor: bool = False
    is_default: bool = False
    port_type: str = ""
    port_label: str = ""
    connected: bool = True
    api: str = ""
    bus: str = ""
    icon: str = ""
    media_class: str = ""
    device_class: str = ""
    muted: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def friendly(self) -> str:
        base = self.description or self.name
        bits = [base]
        if self.kind == KIND_MONITOR:
            bits.append("· monitor of playback (records the computer, NOT you)")
        elif self.kind == KIND_LOOPBACK:
            bits.append("· loopback (records the computer, NOT you)")
        else:
            if self.port_label and self.port_label not in base:
                bits.append(f"· {self.port_label}")
            if self.kind == KIND_LINE:
                bits.append("· line-level input")
            if self.kind in (KIND_VIRTUAL, KIND_UNKNOWN):
                bits.append("· virtual input (not a physical microphone)")
            if self.kind in (KIND_MICROPHONE, KIND_LINE) and not self.connected:
                bits.append("· nothing connected (port reports)")
        if self.is_default:
            bits.append("· system default")
        return " ".join(b for b in bits if b)

    @property
    def usable_input(self) -> bool:
        return (self.kind in (KIND_MICROPHONE, KIND_LINE) and self.connected)


def _pactl(args: list[str], timeout: float = 4.0) -> str:
    try:
        return subprocess.run(["pactl"] + args, capture_output=True,
                              text=True, timeout=timeout).stdout
    except Exception as e:
        log.debug("pactl %s failed: %s", args, e)
        return ""


def _props(block: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for ln in block.splitlines():
        s = ln.strip()
        if ": " in s and not s.startswith("Properties:"):
            k, v = s.split(": ", 1)
            out.setdefault(k, v)
        elif " = " in s:
            k, v = s.split(" = ", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def _parse_records(dump: str, header: str) -> list[dict]:
    blocks = re.split(rf"\n{header} #", "\n" + dump)
    recs = []
    for b in blocks[1:]:
        props = _props(b)
        ports = re.findall(r"\[(\w+)\]\s*([^:(]*?):\s*([^(\n]*?)\(type:\s*([^,)]+),"
                           r"([^)]*)\)", b)
        active = ""
        m = re.search(r"Active Port:\s*(.+)", b)
        if m:
            active = m.group(1).strip()
        recs.append({"raw": b, "props": props, "ports": ports, "active_port": active,
                     "id": b.split("\n", 1)[0].split()[0] if b else ""})
    return recs


def _present(val) -> str:
    """pactl prints `Monitor of Sink: n/a` for a real input — only an actual
    monitor line counts."""
    v = str(val or "").strip()
    return "" if v.lower() in ("", "n/a", "none", "-", "(null)") else v


def classify_source(rec: dict) -> InputDevice:
    props = rec.get("props") or {}
    name = props.get("Name", "")
    desc = props.get("Description", "")
    dclass = props.get("device.class", "")
    media = props.get("media.class", "")
    icon = props.get("device.icon_name", "") or props.get("media.icon_name", "")
    monitor_of = _present(props.get("Monitor of Sink"))
    d = InputDevice(name=name, description=desc, api=props.get("device.api", "")
                    or props.get("Driver", "").lower(),
                    bus=props.get("device.bus", ""), icon=icon,
                    media_class=media, device_class=dclass,
                    muted=str(props.get("Mute", "")).strip().lower() == "yes")

    port_type, port_label, connected = "", "", True
    active = _present(rec.get("active_port"))
    for _dir, plabel, pdetail, ptype, ppw in (rec.get("ports") or []):
        plabel = (plabel or "").strip()
        if active and (plabel in active or active.endswith(plabel)):
            port_type = (ptype or "").strip().lower()
            port_label = (pdetail or "").strip() or plabel
            connected = "not available" not in (ppw or "")
            break
        if not port_type:
            port_type = (ptype or "").strip().lower()
            port_label = (pdetail or "").strip() or plabel
            connected = "not available" not in (ppw or "")
    d.port_type, d.port_label, d.connected = port_type, port_label, connected

    low = f"{desc} {name}".lower()
    if (dclass == "monitor" or media == "Audio/Sink" or monitor_of
            or low.endswith(".monitor") or "monitor of" in low):
        d.kind = KIND_LOOPBACK if "loopback" in low else KIND_MONITOR
        d.is_monitor = True
        d.connected = True      # a monitor is never "unplugged": it follows its sink
        d.notes.append("records computer output, not the operator")
    elif "loopback" in low:
        d.kind = KIND_LOOPBACK
        d.is_monitor = True
    elif (props.get("node.virtual") == "true" or dclass == "filter"
          or "virtual" in media.lower()):
        # remap/null/filter nodes: never a plugged-in microphone, whatever their
        # name says ("…-Mic"); Automatic uses them only as the last resort
        d.kind = KIND_VIRTUAL
    elif port_type in _LINE_PORT_TYPES or any(w in low for w in _LINE_WORDS):
        d.kind = KIND_LINE
    elif (port_type in _MIC_PORT_TYPES or "mic" in port_type
          or any(w in low for w in _MIC_WORDS)
          or "microphone" in icon or "headset" in icon
          or (media == "Audio/Source" and dclass == "sound")):
        d.kind = KIND_MICROPHONE
    elif media == "Audio/Source":
        d.kind = KIND_UNKNOWN
    else:
        d.kind = KIND_VIRTUAL if dclass not in ("", "sound") else KIND_UNKNOWN
    if d.kind in (KIND_MICROPHONE, KIND_LINE) and not d.connected:
        d.notes.append("port reports nothing connected")
    return d


def input_devices() -> list[InputDevice]:
    """Every pulse/PipeWire source, classified from its real metadata, with the
    system default flagged."""
    dflt = ""
    out_d = _pactl(["get-default-source"])
    dflt = out_d.strip()
    devs = [classify_source(r) for r in _parse_records(_pactl(["list", "sources"]),
                                                       "Source")]
    devs = [d for d in devs if d.name]
    for d in devs:
        d.is_default = (d.name == dflt)
    # mics first, then line, then everything else; default first inside a group
    order = {KIND_MICROPHONE: 0, KIND_LINE: 1, KIND_UNKNOWN: 2,
             KIND_VIRTUAL: 3, KIND_MONITOR: 4, KIND_LOOPBACK: 5}
    devs.sort(key=lambda d: (order.get(d.kind, 9), not d.is_default, d.name))
    return devs


_VOL_RE = re.compile(r"(\d+)%")


def _volume_pct(raw: str):
    """Loudest channel of a `Volume:` line in percent (None when unreadable)."""
    vals = [int(v) for v in _VOL_RE.findall(str(raw or ""))]
    return max(vals) if vals else None


def strip_default_suffix(label: str) -> str:
    """A saved label must never carry '· system default': that was true only
    at the moment it was saved (card A4: a stale 'Jabra Elite 85h · system
    default' kept claiming default truth after the sink had disappeared)."""
    return re.sub(r"\s*·\s*system default\s*$", "", str(label or "")).strip()


def output_devices(dump: str | None = None, default_sink: str | None = None) -> list[dict]:
    """Every playback sink with its CURRENT truth: friendly name, whether it
    is the system default right now, mute, loudest channel volume, bus and
    form factor (headset/headphone outputs rarely echo into a microphone)."""
    out = []
    dflt = (_pactl(["get-default-sink"]).strip() if default_sink is None
            else default_sink)
    raw = _pactl(["list", "sinks"]) if dump is None else dump
    for r in _parse_records(raw, "Sink"):
        p = r.get("props") or {}
        name = p.get("Name", "")
        if not name:
            continue
        ports = re.findall(r"\[(\w+)\]\s*([^:(]*?):\s*([^(\n]*?)\(type:\s*([^,)]+),"
                           r"([^)]*)\)", r.get("raw", ""))
        port_label = ""
        active = r.get("active_port") or ""
        for _d, plabel, pdetail, _t, _pw in ports:
            if active and (plabel.strip() in active or active.endswith(plabel.strip())):
                port_label = (pdetail or "").strip() or plabel.strip()
                break
        desc = p.get("Description", "")
        base = " ".join(b for b in (desc or name,
                                    port_label if port_label not in desc else "") if b)
        bits = [base, "· system default" if name == dflt else ""]
        out.append({"name": name, "description": desc, "label": base,
                    "friendly": " ".join(b for b in bits if b),
                    "is_default": name == dflt,
                    "muted": str(p.get("Mute", "")).strip().lower() == "yes",
                    "volume_pct": _volume_pct(p.get("Volume", "")),
                    "bus": p.get("device.bus", ""),
                    "form_factor": p.get("device.form_factor", "")})
    out.sort(key=lambda d: (not d["is_default"], d["name"]))
    return out


OUT_OK = "ok"
OUT_MISSING = "missing"          # the pinned output is not connected right now
OUT_MUTED = "muted"              # the output exists but is muted / at 0 % volume
OUT_NONE = "no_output"           # Automatic, and the system reports no default


def _bt_addr(sink: str) -> str:
    m = re.match(r"bluez_output\.([0-9A-Fa-f_:]+)\.", str(sink or "") + ".")
    return m.group(1) if m else ""


def same_output_device(a: str, b: str) -> bool:
    """The same physical output: the identical sink, or the same Bluetooth
    headset under another profile node (a NON-EMPTY address on both sides —
    two ordinary sinks both have no address and are NOT the same device)."""
    if a and a == b:
        return True
    addr = _bt_addr(a)
    return bool(addr) and addr == _bt_addr(b)


def choose_output(configured: str, rows: list[dict], default_sink: str = "",
                  saved_label: str = "") -> dict:
    """Which sink a reply plays on, and whether it can be heard there.

    ""  = Automatic: follows the system default AS IT IS NOW.
    name = pinned: that sink only. If it disappears the answer is MISSING —
    never the default: PipeWire would silently play a stream aimed at a
    vanished sink on whatever the default is (measured 2026-10-24: a stream
    with target.object=bluez_output.… landed on the Jabra Link 370), so the
    app must refuse instead of trusting the sound server to fail. The same
    Bluetooth headset under another profile node (A2DP <-> headset mode) is
    the same physical device and is followed, labelled as such.

    Returns {mode, configured, device, label, state, reason, muted,
    volume_pct, playable, is_default, headset}."""
    by_name = {r["name"]: r for r in rows or []}
    mode = "pinned" if configured else "auto"
    label_saved = strip_default_suffix(saved_label) or configured

    def res(state, row=None, reason="", device=""):
        dev = (row or {}).get("name") or device
        label = ((row or {}).get("label") or (row or {}).get("friendly")
                 or label_saved or dev)
        ff = str((row or {}).get("form_factor") or "").lower()
        return {"mode": mode, "configured": configured, "device": dev,
                "label": strip_default_suffix(label), "state": state,
                "reason": reason, "muted": bool((row or {}).get("muted")),
                "volume_pct": (row or {}).get("volume_pct"),
                "is_default": bool(row and row.get("name") == default_sink),
                "headset": ff in ("headset", "headphone", "hands-free")
                or dev.startswith("bluez_output."),
                "playable": state == OUT_OK}

    if configured:
        row = by_name.get(configured)
        note = ""
        if row is None and _bt_addr(configured):
            addr = _bt_addr(configured)
            row = next((r for n, r in by_name.items() if _bt_addr(n) == addr), None)
            note = "same headset in another Bluetooth profile" if row else ""
        if row is None:
            return res(OUT_MISSING, None,
                       f"the chosen speaker {label_saved!r} is not connected right now "
                       "— nothing will be played anywhere else. Reconnect it, or pick "
                       "another output (or Automatic) in Settings → Speaker",
                       device=configured)
    else:
        row = by_name.get(default_sink)
        note = "automatic: the system default output"
        if row is None:
            return res(OUT_NONE, None,
                       "the system reports no default output — connect a speaker or "
                       "headset (Automatic follows the system default)",
                       device=default_sink)
    vol = row.get("volume_pct")
    if row.get("muted"):
        return res(OUT_MUTED, row, f"{row.get('label') or row['name']} is muted in the "
                                   "system — unmute it to hear the head")
    if vol is not None and vol <= 0:
        return res(OUT_MUTED, row, f"{row.get('label') or row['name']} is at 0 % volume "
                                   "— raise it to hear the head")
    return res(OUT_OK, row, note)


def bt_headsets(cards_dump: str | None = None) -> list[dict]:
    """Bluetooth headsets and the profile they are in (from `pactl list cards`).

    A headset in a playback-only profile (A2DP) has NO microphone on Linux; its
    mic exists only in a headset profile (HSP/HFP). Browsers get it anyway
    because WirePlumber switches the profile while an app records with the
    "Communication" role — `choose_input` offers the same."""
    dump = _pactl(["list", "cards"]) if cards_dump is None else cards_dump
    out = []
    for rec in _parse_records(dump, "Card"):
        raw = rec.get("raw") or ""
        props = rec.get("props") or {}
        name = props.get("Name", "")
        if not name.startswith("bluez_card."):
            continue
        profiles = re.findall(r"^\s+([\w-]+): (.+?) \(sinks: (\d+), sources: (\d+), "
                              r"priority: (\d+), available: (\w+)\)", raw, re.M)
        active = props.get("Active Profile", "")
        with_mic = [(int(pr), pid) for pid, _d, _sk, src, pr, av in profiles
                    if int(src) > 0 and av == "yes"]
        act_src = next((int(src) for pid, _d, _sk, src, _pr, _av in profiles
                        if pid == active), 0)
        out.append({"card": name, "addr": name.split(".", 1)[1],
                    "description": props.get("device.description", "") or name,
                    "active_profile": active,
                    "playback_only": act_src == 0 and active not in ("", "off"),
                    "headset_profile": max(with_mic)[1] if with_mic else ""})
    return out


def choose_input(configured: str, devices: list[InputDevice],
                 default_source: str = "", allow_test_input: bool = False,
                 bt: list[dict] | None = None, default_sink: str = "") -> dict:
    """The safety policy behind `_input_device()`. Returns
    {state, device, label, reason, candidates, microphone_hint}."""
    by_name = {d.name: d for d in devices}
    mics = [d for d in devices if d.kind == KIND_MICROPHONE and d.connected]
    lines = [d for d in devices if d.kind == KIND_LINE and d.connected]
    unplugged = [d for d in devices
                 if d.kind in (KIND_MICROPHONE, KIND_LINE) and not d.connected]
    dflt = by_name.get(default_source)

    def res(state, device="", dev=None, reason="", candidates=None):
        if dev is None and device:
            dev = by_name.get(device)
        return {"state": state, "device": device or "",
                "label": dev.friendly if dev is not None else "",
                "kind": getattr(dev, "kind", "") or "",
                "reason": reason,
                "candidates": [d.name for d in (candidates or [])],
                "microphone_hint": (mics[0].friendly if mics else
                                    (lines[0].friendly if lines else
                                     (unplugged[0].friendly if unplugged else
                                      "no microphone reported by the system"))),
                "usable": state in (STATE_OK, STATE_TEST),
                "test_input": state == STATE_TEST}

    if configured:
        dev = by_name.get(configured)
        if dev is None:
            # intentionally NOT falling back to the default source: a
            # disappeared microphone must never silently become the speaker
            # monitor of whatever else is around.
            return res(STATE_UNAVAILABLE, configured, None,
                       f"selected input {configured!r} is not present right now "
                       "(unplugged or its profile changed)")
        if dev.is_monitor:
            if allow_test_input:
                return res(STATE_TEST, configured, dev,
                           "TEST INPUT in use: this records computer playback, "
                           "not your voice (advanced/QA only)")
            return res(STATE_SETUP, configured, dev,
                       "the selected input is a monitor of playback — it would "
                       "record the computer instead of you; pick a microphone")
        if not dev.connected:
            # The operator picked this physical input on purpose even though the
            # jack sensor reports nothing: honour the choice, but say so, and
            # let the live level be the truth (never "listening" on a dead port).
            return res(STATE_OK, configured, dev,
                       "the port reports nothing connected — if the level stays "
                       "empty this input is dead")
        return res(STATE_OK, configured, dev, "")

    # Nothing configured = AUTOMATIC (operator ruling 2026-10-23: "it should use
    # any mic that is plugged in"). Use the system default when it is a real,
    # connected input; otherwise any connected microphone, then line-in. A
    # playback monitor is NEVER picked automatically (a virtual input only as the
    # last resort, below), and nothing on the system
    # is changed: this only chooses what HologramChat itself records.
    # the default only counts when it IS a plugged-in microphone/line input: a
    # virtual, loopback or unknown-type source is skipped like a monitor (AU #1)
    if (dflt is not None and dflt.kind in (KIND_MICROPHONE, KIND_LINE)
            and dflt.connected and not dflt.is_monitor):
        return res(STATE_OK, dflt.name, dflt, "automatic: the system default input")
    pool = mics or lines
    if pool:
        pick = pool[0]
        why = ("automatic: " + ("the system default is a playback monitor, so "
                                if dflt is not None and dflt.is_monitor else
                                "the system default is not connected, so "
                                if dflt is not None and not dflt.connected else
                                f"the system default is a {dflt.kind} source, so "
                                if dflt is not None else
                                "no system default input, so ")
               + f"using the plugged-in {pick.kind.replace('-', ' ')}")
        return res(STATE_OK, pick.name, pick, why, candidates=pool)
    # A Bluetooth headset playing our audio in a playback-only profile: its mic
    # turns on while we record with the Communication role (WirePlumber's own
    # policy, the same thing a browser call does) — operator 2026-10-23: "detect
    # what mic you have in similar way how browser does it". WirePlumber only
    # switches the headset that is the DEFAULT SINK, so only that one qualifies.
    for h in bt or []:
        if (h.get("playback_only") and h.get("headset_profile")
                and default_sink.startswith(f"bluez_output.{h['addr']}")):
            r = res(STATE_OK, "", None,
                    f"automatic: {h['description']} is in playback-only mode — its "
                    "microphone turns on (headset mode) while you talk, like in a "
                    "browser call, and high-quality playback returns after")
            r.update(label=f"{h['description']} · headset microphone (turns on while "
                           "you talk)", kind="bluetooth-headset", bt_wake=dict(h))
            return r
    # Last resort, still automatic (operator 2026-10-23: "virtual must work still
    # in case", so coding agents can test voice with an owned virtual mic): a
    # connected virtual/other source that is NOT a monitor or loopback, default
    # first. It never beats a plugged-in microphone or line-in above.
    virtuals = [d for d in devices if d.kind in (KIND_VIRTUAL, KIND_UNKNOWN)
                and d.connected and not d.is_monitor]
    if virtuals:
        pick = next((d for d in virtuals if d is dflt), virtuals[0])
        return res(STATE_OK, pick.name, pick,
                   "automatic: no microphone is plugged in, so using the virtual "
                   "input " + repr(pick.description or pick.name)
                   + " (not a physical microphone)", candidates=virtuals)
    if not devices:
        return res(STATE_NO_INPUT, reason="the system reports no audio inputs")
    if dflt is not None and dflt.is_monitor and allow_test_input:
        return res(STATE_TEST, dflt.name, dflt,
                   f"the system default input is {dflt.description or dflt.name!r}, "
                   "a playback monitor — TEST INPUT mode: this records computer "
                   "playback, not your voice (advanced/QA only)")
    if unplugged:
        return res(STATE_SETUP, reason=
                   "no microphone is plugged in: the system has microphone ports "
                   "but reports nothing connected — plug one in (it is picked up "
                   "automatically)", candidates=unplugged)
    return res(STATE_SETUP, dflt.name if dflt is not None else "", dflt, reason=
               "no microphone is plugged in — plug one in (it is picked up "
               "automatically; a playback monitor is never used)")


def snapshot(devices: list[InputDevice] | None = None) -> list[dict]:
    return [asdict(d) for d in (devices if devices is not None else input_devices())]

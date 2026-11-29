"""HologramChat Station: screenshot paste / drop into an agent session (train run 2026-10-25_0002).

The rail's paste and drop callbacks, its async clipboard reads with stale-callback drops, the
chip lifecycle around Send, and the image turn through the REAL VoiceFlow/ReplyPoller send path:
ids ride ``send_turn``, speech is armed only by a clean commit, and an upload never arms it.
"""
from __future__ import annotations

import email.parser
import email.policy
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from heads import station_attach, voice_loop        # noqa: E402
from heads.session import SendResult, TalkClient     # noqa: E402
from heads.station_attach import AttachRail, Chip, local_image_paths  # noqa: E402
from heads.voice_loop import ReplyPoller, VoiceFlow  # noqa: E402


@pytest.fixture(autouse=True)
def run_idle_now(monkeypatch):
    monkeypatch.setattr(voice_loop.GLib, "idle_add", lambda cb, *a: cb(*a))
    monkeypatch.setattr(station_attach.GLib, "idle_add", lambda cb, *a: cb(*a))


class Entry:
    """Just enough of Gtk.Entry for the paste path."""

    def __init__(self, text=""):
        self.text, self.pos, self.stopped, self.sensitive, self.tip = text, len(text), [], True, None

    def stop_emission_by_name(self, name): self.stopped.append(name)
    def get_selection_bounds(self): return ()
    def delete_text(self, a, b): self.text = self.text[:a] + self.text[b:]
    def get_position(self): return self.pos
    def set_position(self, p): self.pos = p
    def insert_text(self, t, pos):
        self.text = self.text[:pos] + t + self.text[pos:]
        return pos + len(t)
    def get_text(self): return self.text
    def set_text(self, t): self.text = t
    def set_sensitive(self, v): self.sensitive = v
    def set_tooltip_text(self, t): self.tip = t
    def grab_focus(self): pass


class Clipboard:
    """A clipboard whose answers arrive LATER (like GTK's async requests): each request is
    queued and ``run()`` delivers them, so a test can change the session in between."""

    def __init__(self, targets, image=None, uris=None, text=None):
        self.targets, self.image, self.uris, self.text = targets, image, uris, text
        self.queue = []

    def request_targets(self, cb): self.queue.append(lambda: cb(self, self.targets, len(self.targets)))
    def request_image(self, cb): self.queue.append(lambda: cb(self, self.image))
    def request_uris(self, cb): self.queue.append(lambda: cb(self, self.uris))
    def request_text(self, cb): self.queue.append(lambda: cb(self, self.text))

    def run(self):
        while self.queue:
            self.queue.pop(0)()


def make_rail(monkeypatch, clip=None, pane="pane-A"):
    lane = SimpleNamespace(pane_id=pane)
    statuses = []
    panel = SimpleNamespace(lane_id="cli", st=SimpleNamespace(
        ctrl=SimpleNamespace(lanes={"cli": lane}), client=None),
        set_status=statuses.append, sync_send_state=lambda: None)
    rail = AttachRail.__new__(AttachRail)
    rail.panel, rail.chips, rail._support, rail._gen, rail.sending = panel, {}, {}, 0, False
    rail.render = lambda: None
    added = []
    rail.add_pixbuf = lambda pb, gesture: added.append(("pixbuf", pb, gesture))
    rail.add_files = lambda paths, gesture: added.append(("files", list(paths), gesture))
    if clip is not None:
        monkeypatch.setattr(AttachRail, "_clipboard", staticmethod(lambda: clip))
    monkeypatch.setattr(AttachRail, "_has_image", staticmethod(lambda a: "image/png" in a))
    monkeypatch.setattr(AttachRail, "_has_uri", staticmethod(lambda a: "text/uri-list" in a))
    return rail, lane, added, statuses


# ------------------------------------------------------------------ paste


def test_image_paste_stages_a_chip_and_types_nothing(monkeypatch):
    clip = Clipboard(["image/png", "TARGETS"], image="PIXBUF")
    rail, lane, added, _ = make_rail(monkeypatch, clip)
    entry = Entry("caption")
    assert rail.on_paste_clipboard(entry) is True
    assert entry.stopped == ["paste-clipboard"], "the default paste is stopped"
    clip.run()
    assert added == [("pixbuf", "PIXBUF", "paste")] and entry.text == "caption"


def test_text_paste_is_inserted_exactly_once(monkeypatch):
    clip = Clipboard(["UTF8_STRING", "TARGETS"], text="hello")
    rail, lane, added, _ = make_rail(monkeypatch, clip)
    entry = Entry("say ")
    rail.on_paste_clipboard(entry)
    clip.run()
    assert entry.text == "say hello" and added == []


def test_copied_image_file_attaches_and_other_files_paste_their_text(monkeypatch, tmp_path):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n")
    clip = Clipboard(["text/uri-list"], uris=[shot.as_uri()])
    rail, lane, added, _ = make_rail(monkeypatch, clip)
    entry = Entry()
    rail.on_paste_clipboard(entry)
    clip.run()
    assert added == [("files", [str(shot)], "paste")] and entry.text == ""
    notes = tmp_path / "notes.txt"
    notes.write_text("x", encoding="utf-8")
    clip2 = Clipboard(["text/uri-list", "UTF8_STRING"], uris=[notes.as_uri()], text=str(notes))
    rail2, _l, added2, _ = make_rail(monkeypatch, clip2)
    entry2 = Entry()
    rail2.on_paste_clipboard(entry2)
    clip2.run()
    assert added2 == [] and entry2.text == str(notes)


def test_a_paste_whose_session_changed_meanwhile_is_dropped(monkeypatch):
    clip = Clipboard(["image/png"], image="PIXBUF")
    rail, lane, added, _ = make_rail(monkeypatch, clip)
    entry = Entry()
    rail.on_paste_clipboard(entry)
    lane.pane_id = "pane-B"                       # the operator switched session meanwhile
    clip.run()
    assert added == [] and entry.text == ""
    clip3 = Clipboard(["UTF8_STRING"], text="late words")
    rail3, lane3, added3, _ = make_rail(monkeypatch, clip3)
    rail3.on_paste_clipboard(entry)
    rail3.pane_changed = AttachRail.pane_changed.__get__(rail3)
    rail3.pane_changed()                          # same pane id, new generation
    clip3.run()
    assert entry.text == "", "a stale text callback is dropped too"


def test_unreadable_clipboard_image_says_so(monkeypatch):
    clip = Clipboard(["image/png"], image=None)
    rail, lane, added, statuses = make_rail(monkeypatch, clip)
    rail.on_paste_clipboard(Entry())
    clip.run()
    assert added == [] and "could not be read" in statuses[-1]


# ------------------------------------------------------------------ drop


def test_local_image_paths_accept_only_local_image_files(tmp_path):
    png = tmp_path / "a b é.png"
    png.write_bytes(b"x")
    (tmp_path / "dir.png").mkdir()
    txt = tmp_path / "t.txt"
    txt.write_text("x", encoding="utf-8")
    paths, refused = local_image_paths([
        png.as_uri(), "https://example.com/x.png", str(tmp_path / "dir.png"),
        txt.as_uri(), "file://otherhost/srv/x.png", "data:image/png;base64,AAAA",
        "# comment", str(png)])
    assert paths == [str(png), str(png)] and refused == 5


class DragData:
    def __init__(self, uris=None, pixbuf=None, text=None):
        self._u, self._p, self._t = uris, pixbuf, text

    def get_uris(self): return self._u
    def get_pixbuf(self): return self._p
    def get_text(self): return self._t


def test_drop_on_the_dock_takes_files_and_raw_images(monkeypatch, tmp_path):
    shot = tmp_path / "s.png"
    shot.write_bytes(b"x")
    rail, lane, added, statuses = make_rail(monkeypatch)
    rail.on_drag_data(None, None, 0, 0, DragData(uris=[shot.as_uri(), "https://x/y.png"]), 0, 0)
    assert added == [("files", [str(shot)], "drop")] and "not attached" in statuses[-1]
    rail.on_drag_data(None, None, 0, 0, DragData(pixbuf="PB"), 0, 0)
    assert added[-1] == ("pixbuf", "PB", "drop")


def test_drop_on_the_entry_attaches_image_files_but_keeps_text_drops(monkeypatch, tmp_path):
    shot = tmp_path / "s.png"
    shot.write_bytes(b"x")
    finished = []
    monkeypatch.setattr(station_attach.Gtk, "drag_finish",
                        lambda ctx, ok, delete, t: finished.append(ok))
    rail, lane, added, _ = make_rail(monkeypatch)
    entry = Entry()
    assert rail.on_entry_drag_data(entry, "ctx", 0, 0, DragData(text=str(shot)), 0, 1) is True
    assert added == [("files", [str(shot)], "drop")] and entry.stopped == ["drag-data-received"]
    assert finished == [True]
    entry2 = Entry()
    assert rail.on_entry_drag_data(entry2, "ctx", 0, 0, DragData(text="plain words"), 0, 1) is False
    assert entry2.stopped == [], "a text drop keeps the entry's own handler"


# ------------------------------------------------------------------ uploads + send


def real_rail(monkeypatch, client, pane="pane-A"):
    rail, lane, _added, statuses = make_rail(monkeypatch)
    del rail.add_pixbuf, rail.add_files
    rail.panel.st.client = client
    return rail, lane, statuses


class UploadClient:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.uploads, self.discarded = [], []
        self.gate = threading.Event()
        self.gate.set()
        self.extra = {}                  # e.g. limits / max_images, as /image_support reports them

    def image_support(self, pane):
        return {"enabled": self.enabled, "cli": "kimi" if not self.enabled else "claude",
                "reason": "image paste not supported for kimi yet", **self.extra}

    def upload_attachment(self, pane, data, name, gesture):
        self.gate.wait(5)
        self.uploads.append((pane, name, gesture, data))
        return True, {"id": f"id{len(self.uploads)}", "width": 3, "height": 2, "bytes": len(data)}

    def discard_attachment(self, pane, att):
        self.discarded.append((pane, att))


def wait_for(cond, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_files_upload_through_the_observatory_api_and_become_ready(monkeypatch, tmp_path):
    a, b = tmp_path / "a.png", tmp_path / "b.png"
    a.write_bytes(b"AAAA")
    b.write_bytes(b"BBBB")
    client = UploadClient()
    rail, lane, _ = real_rail(monkeypatch, client)
    rail.add_files([str(a), str(b)], "drop")
    assert wait_for(lambda: all(c.state == "ready" for c in rail.current()))
    assert sorted((u[1], u[2]) for u in client.uploads) == [("a.png", "drop"), ("b.png", "drop")]
    ids, problem = rail.for_send()
    assert problem == "" and sorted(ids) == ["id1", "id2"]


def test_disabled_cli_and_oversize_files_become_red_chips(monkeypatch, tmp_path):
    a = tmp_path / "a.png"
    a.write_bytes(b"AAAA")
    client = UploadClient(enabled=False)
    rail, lane, statuses = real_rail(monkeypatch, client)
    rail.add_files([str(a)], "paste")
    assert wait_for(lambda: rail.current() and rail.current()[0].state == "error")
    assert "not supported for kimi" in rail.current()[0].error and client.uploads == []
    assert rail.for_send()[1].startswith("remove the image")
    big = tmp_path / "big.png"
    big.write_bytes(b"\0" * (station_attach.MAX_BYTES + 1))
    rail2, _l, _s = real_rail(monkeypatch, UploadClient())
    rail2.add_files([str(big)], "drop")
    assert wait_for(lambda: rail2.current() and rail2.current()[0].state == "error")
    assert "5 MB" in rail2.current()[0].error


def test_a_chip_removed_while_uploading_is_discarded_not_attached(monkeypatch, tmp_path):
    a = tmp_path / "a.png"
    a.write_bytes(b"AAAA")
    client = UploadClient()
    client.gate.clear()
    rail, lane, _ = real_rail(monkeypatch, client)
    rail.add_files([str(a)], "paste")
    assert rail.for_send()[1].startswith("wait"), "Send waits while an upload is pending"
    chip = rail.current()[0]
    rail.remove(chip)
    client.gate.set()
    assert wait_for(lambda: client.discarded == [("pane-A", "id1")])
    assert rail.current() == []


def test_a_late_upload_lands_in_its_own_session_not_the_shown_one(monkeypatch, tmp_path):
    a = tmp_path / "a.png"
    a.write_bytes(b"AAAA")
    client = UploadClient()
    client.gate.clear()
    rail, lane, _ = real_rail(monkeypatch, client)
    rail.add_files([str(a)], "paste")
    lane.pane_id = "pane-B"
    client.gate.set()
    assert wait_for(lambda: rail.chips["pane-A"][0].state == "ready")
    assert rail.current() == [] and rail.for_send() == ([], "")


def test_chips_clear_only_when_the_send_is_accepted(monkeypatch):
    rail, lane, _ = real_rail(monkeypatch, UploadClient())
    rail.chips["pane-A"] = [Chip(pane="pane-A", name="a", state="ready", id="id1"),
                            Chip(pane="pane-A", name="b", state="ready", id="id2")]
    rail.begin_send(["id1", "id2"])
    rail.end_send(False)
    assert [c.id for c in rail.current()] == ["id1", "id2"] and not rail.sending
    rail.begin_send(["id1"])
    rail.end_send(True)
    assert [c.id for c in rail.current()] == ["id2"]


def test_station_composer_sends_ids_once_and_keeps_them_on_refusal():
    from heads.station_lane import LanePanel
    panel = LanePanel.__new__(LanePanel)
    panel.lane_id = "cli"
    panel.entry, panel.send_btn = Entry(), Entry()
    sent = []
    panel.st = SimpleNamespace(send_typed=lambda lane, text, **kw: sent.append((text, kw)),
                               ctrl=SimpleNamespace(lanes={"cli": SimpleNamespace(pane_id="pane-A")}))
    panel.set_status = lambda t: None
    rail = AttachRail.__new__(AttachRail)
    rail.panel, rail._support, rail._gen, rail.sending = panel, {}, 0, False
    rail.render = lambda: None
    rail.chips = {"pane-A": [Chip(pane="pane-A", name="a", state="ready", id="id1")]}
    panel.attach = rail
    panel.on_typed_send()                       # image-only: allowed, no words invented
    panel.on_typed_send()                       # a second Enter while in flight
    assert sent == [("", {"attachment_ids": ["id1"]})]
    panel.composer_result("", False, "kept here — not sent")
    assert [c.id for c in rail.current()] == ["id1"], "a refusal keeps the image"
    panel.entry.text = "what is this?"
    panel.on_typed_send()
    panel.composer_result("what is this?", True)
    assert sent[-1] == ("what is this?", {"attachment_ids": ["id1"]})
    assert rail.current() == [] and panel.entry.text == ""
    rail.chips["pane-A"] = [Chip(pane="pane-A", name="u", state="uploading")]
    panel.entry.text = "x"
    panel.on_typed_send()
    assert len(sent) == 2, "Send waits for the upload"


# ------------------------------------------------------------------ VoiceFlow + TalkClient


class Ctrl:
    def __init__(self):
        self.lanes = {"cli": SimpleNamespace(pane_id="pane-A", chat_session="", voice="",
                                             channel_on=False, voice_state="idle")}
        self._epoch = 0
        self.events, self.said, self.statuses, self.results = [], [], [], []

    def epoch(self, _l): return self._epoch
    def invalidate_lane(self, _l, reason=""): self._epoch += 1
    def note_event(self, name, **kw): self.events.append((name, kw))
    def current_rt(self, _l): return "rt"
    def open_round_trip(self, _l, rt_id="", condition=""): return "rt-1"
    def note_you_said(self, lane, text):
        self.said.append(text)
        return "said-1"
    def set_status(self, lane, text): self.statuses.append(text)
    def composer_result(self, lane, text, sent, why="", ack=None):
        self.results.append((text, sent))


def make_flow(result):
    ctrl = Ctrl()
    flow = VoiceFlow.__new__(VoiceFlow)
    flow.ctrl, flow.cfg, flow._send_inflight = ctrl, {"audio": {}}, {}
    flow.audio = SimpleNamespace(cancel_speak=lambda *a: None, _err=lambda *a: None,
                                 _set_state=lambda *a: None)
    calls, arms = [], []
    flow.client = SimpleNamespace(send_turn=lambda pid, text, **kw: (calls.append((pid, text, kw)),
                                                                    result)[1])
    flow.pollers = {"cli": SimpleNamespace(arm=arms.append, armed=False, arm_for=None)}
    flow.pane_for = lambda lane: "pane-A"
    flow.set_status = lambda lane, text: ctrl.statuses.append(text)
    return flow, ctrl, calls, arms


def test_image_turn_rides_the_typed_send_and_arms_only_on_a_clean_commit():
    ok = SendResult(True, delivered=True, commit={"seq": 4, "text": "/x.png hi", "at": 1.0})
    flow, ctrl, calls, arms = make_flow(ok)
    flow.typed_send("cli", "what is this?", attachment_ids=["id1", "id2"])
    assert wait_for(lambda: not flow._send_inflight)
    assert calls == [("pane-A", "what is this?", {"attachment_ids": ["id1", "id2"]})]
    assert ctrl.said == ["🖼 2 images · what is this?"]
    assert [a["seq"] for a in arms] == [4] and ctrl.results == [("what is this?", True)]
    refused = SendResult(False, error="image paste not supported for kimi yet")
    flow2, ctrl2, calls2, arms2 = make_flow(refused)
    flow2.typed_send("cli", "", attachment_ids=["id9"])
    assert wait_for(lambda: not flow2._send_inflight)
    assert ctrl2.said == ["🖼 1 image (image only)"]
    assert arms2 == [] and ctrl2.results == [("", False)], "refused: kept, nothing armed"


def test_images_never_go_to_the_local_model_lane():
    flow, ctrl, calls, arms = make_flow(SendResult(True))
    flow.transcribe_to("local_llm", "hi", {"typed": True, "attachment_ids": ["id1"]})
    assert calls == [] and ctrl.said == [] and "coding-agent" in ctrl.statuses[-1]


def test_talkclient_send_turn_carries_ids_and_reports_an_image_refusal(monkeypatch):
    c = TalkClient({"observatory_base": "http://obs"})
    seen = []

    def req(method, path, payload=None, timeout=15.0):
        seen.append(payload)
        return 409, {"ok": False, "sent": False, "image_turn_refused": True,
                     "error": "image paste not supported for kimi yet"}
    monkeypatch.setattr(c, "_req", req)
    r = c.send_turn("pane-A", "hi", attachment_ids=["id1"])
    assert seen[0]["attachment_ids"] == ["id1"] and seen[0]["guard_approval"] is True
    assert seen[0]["require_empty_composer"] is True
    assert not r.ok and r.commit is None and "kimi" in r.error
    c.send_turn("pane-A", "plain")
    assert "attachment_ids" not in seen[-1], "text-only sends are unchanged"


def test_talkclient_upload_is_a_parseable_multipart_post(monkeypatch):
    c = TalkClient({"observatory_base": "http://obs"})
    captured = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"ok": true, "attachments": [{"id": "abc", "width": 2}]}'

    def urlopen(req, timeout=0):
        captured["url"], captured["body"] = req.full_url, req.data
        captured["ctype"] = req.headers["Content-type"]
        return Resp()
    monkeypatch.setattr("heads.session.urllib.request.urlopen", urlopen)
    ok, att = c.upload_attachment("pane-A", b"\x89PNGDATA", 'my "shot".png', "paste")
    assert ok and att["id"] == "abc"
    assert captured["url"] == ("http://obs/api/heads/sessions/pane-A/attachments"
                               "?surface=station&gesture=paste")
    head = f"Content-Type: {captured['ctype']}\r\n\r\n".encode()
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + captured["body"])
    [part] = list(msg.iter_parts())
    assert part.get_param("name", header="content-disposition") == "files"
    assert part.get_payload(decode=True) == b"\x89PNGDATA"


# ------------------------------------------------- AU rework #1: the lane moves on mid-send


def _cross_pane(result=None, raises=None):
    """A Station image send whose /send answer arrives AFTER the operator switched session:
    the real LanePanel + AttachRail + VoiceFlow, with send_turn held until the switch."""
    import threading as _t
    from heads.station_lane import LanePanel
    flow, ctrl, calls, arms = make_flow(result)
    entered, release = _t.Event(), _t.Event()

    def send(pid, text, **kw):
        calls.append((pid, text, kw))
        entered.set()
        release.wait(5)
        if raises is not None:
            raise raises
        return result
    flow.client.send_turn = send
    panel = LanePanel.__new__(LanePanel)
    panel.lane_id = "cli"
    panel.entry, panel.send_btn = Entry("what is this?"), Entry()
    panel.set_status = lambda t: None
    panel.st = SimpleNamespace(ctrl=ctrl, send_typed=lambda lane, text, **kw: flow.typed_send(
        lane, text, **kw))
    rail = AttachRail.__new__(AttachRail)
    rail.panel, rail._support, rail._gen, rail.sending = panel, {}, 0, False
    rail.render = lambda: None
    rail.chips = {"pane-A": [Chip(pane="pane-A", name="a", state="ready", id="id1")],
                  "pane-B": [Chip(pane="pane-B", name="b", state="ready", id="idB")]}
    panel.attach = rail
    results = []

    def composer_result(lane, text, sent, why="", ack=None):
        results.append((text, sent, why))
        panel.composer_result(text, sent, why, ack)
    ctrl.composer_result = composer_result
    panel.on_typed_send()
    assert entered.wait(2)
    assert not panel.entry.sensitive and rail.sending
    ctrl.lanes["cli"].pane_id = "pane-B"          # TALKING TO changed while /send is in flight
    ctrl.invalidate_lane("cli", "pane switched")
    rail.pane_changed()
    release.set()
    assert wait_for(lambda: not flow._send_inflight)
    return panel, rail, calls, arms, results


def test_an_ack_after_a_session_switch_releases_the_composer_and_clears_only_the_sent_chip():
    ok = SendResult(True, delivered=True, commit={"seq": 5, "text": "/a.png what is this?",
                                                  "at": 1.0})
    panel, rail, calls, arms, results = _cross_pane(ok)
    assert [c[0] for c in calls] == ["pane-A"], "exactly one send, to the ORIGINAL pane"
    assert arms == [], "the old turn is never armed for speech after the switch"
    assert panel.entry.sensitive and panel.send_btn.sensitive and not rail.sending
    assert panel.entry.text == "" and results == [("what is this?", True, "")]
    assert rail.chips["pane-A"] == [], "the delivered image left pane A's draft"
    assert [c.id for c in rail.chips["pane-B"]] == ["idB"], "pane B's draft is untouched"


def test_a_refusal_after_a_session_switch_keeps_the_text_and_the_image():
    refused = SendResult(False, error="the terminal already has an unsent draft",
                         conflict={"draft_kind": "draft"})
    panel, rail, calls, arms, results = _cross_pane(refused)
    assert arms == [] and panel.entry.sensitive and not rail.sending
    assert panel.entry.text == "what is this?" and results[0][1] is False
    assert [c.id for c in rail.chips["pane-A"]] == ["id1"], "a refused image stays for a retry"
    assert [c.id for c in rail.chips["pane-B"]] == ["idB"]


def test_a_crashed_send_never_wedges_the_composer():
    panel, rail, calls, arms, results = _cross_pane(raises=RuntimeError("socket closed"))
    assert arms == [] and panel.entry.sensitive and panel.send_btn.sensitive
    assert not rail.sending and len(results) == 1 and results[0][1] is False
    assert [c.id for c in rail.chips["pane-A"]] == ["id1"]


# ------------------------------------------------------------------ the one ceiling (server-side)


def test_the_cap_is_whatever_the_server_reports_never_a_station_number():
    assert station_attach.image_cap({}) is None, "unknown until /image_support answers"
    assert station_attach.image_cap({"limits": {"max_per_turn": 20}}) == 20
    assert station_attach.image_cap({"limits": {"max_per_turn": 20}, "max_images": 2}) == 2
    assert not hasattr(station_attach, "MAX_CHIPS")
    sup = {"limits": {"max_per_turn": 20}, "cli": "claude"}
    assert station_attach.over_cap_reason(sup, 19) == ""
    assert station_attach.over_cap_reason(sup, 20).startswith("at most 20 images per message")
    own = {"limits": {"max_per_turn": 20}, "max_images": 2, "cli": "hermes"}
    assert station_attach.over_cap_reason(own, 2).startswith("hermes reads at most 2 images")


def test_a_chip_past_the_servers_ceiling_goes_red_in_its_own_order(monkeypatch, tmp_path):
    paths = []
    for i in range(4):
        f = tmp_path / f"{i}.png"
        f.write_bytes(b"X" * (i + 1))
        paths.append(str(f))
    client = UploadClient()
    client.extra = {"limits": {"max_per_turn": 3}}
    rail, lane, _ = real_rail(monkeypatch, client)
    rail.add_files(paths, "drop")
    assert wait_for(lambda: all(c.state != "uploading" for c in rail.current()))
    states = [(c.name, c.state) for c in rail.current()]
    assert states == [("0.png", "ready"), ("1.png", "ready"), ("2.png", "ready"),
                      ("3.png", "error")]
    assert rail.current()[3].error.startswith("at most 3 images per message")
    assert len(client.uploads) == 3, "the refused image never uploads"
    assert rail.for_send()[1] == "remove the image marked in red first (✕)"

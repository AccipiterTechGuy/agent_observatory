"""Native Mac bridge safety; no GUI, microphone, model or network required.

Moved here from heads/platform/darwin/tests on 2026-11-11 so the observatory gate
(testpaths includes heads/tests) collects it; it skips off macOS."""
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="native Darwin implementation")


@pytest.fixture
def native(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    from heads.platform.darwin import bridge
    from heads.config import Config
    events = []
    monkeypatch.setattr(bridge, "emit", events.append)
    ctrl = bridge.dispatcher.call(bridge.NativeController, Config(str(tmp_path / "config.json")))
    ctrl.audio = bridge.NativeAudio(ctrl)
    return bridge, ctrl, events


@pytest.fixture
def socket_root(monkeypatch):
    """A private stand-in for ``/tmp`` as the parent of the activation-socket folder.

    Added 2026-11-11 (MAC-037): two tests used — and one `chmod`ed — the real, shared
    ``/tmp/hologramchat-<uid>``, the folder a RUNNING HologramChat's socket lives in, so a
    test run could break a live app and two test runs on one Mac could fail each other. The
    stand-in is created directly under ``/tmp`` because a socket path has ~100 bytes and
    pytest's ``tmp_path`` alone is nearly that long on macOS.
    """
    from heads.platform.darwin import control
    real = Path("/tmp") / f"hologramchat-{os.getuid()}"
    before = (real.stat().st_mode, real.stat().st_mtime_ns) if real.exists() else None
    root = Path(tempfile.mkdtemp(prefix="hc-test-", dir="/tmp"))
    monkeypatch.setattr(control, "SOCKET_DIR_ROOT", root)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)
    after = (real.stat().st_mode, real.stat().st_mtime_ns) if real.exists() else None
    assert after == before, "the test touched the real shared activation-socket folder"


def test_ptt_uses_shared_controller_and_tags_epoch_before_native_capture(native):
    bridge, ctrl, events = native
    bridge.dispatcher.call(ctrl.ptt_down, "cli")
    capture = next(e for e in events if e.get("action") == "capture")
    assert capture["tag"]["epoch"] == ctrl.epoch("cli") == 1
    assert ctrl.audio.segment_active("cli")
    assert not ctrl.audio.segment_active("local_llm")


def test_transcribing_holds_old_reply_and_stale_capture_cannot_send(native):
    bridge, ctrl, events = native
    bridge.dispatcher.call(ctrl.ptt_down, "cli")
    tag = next(e["tag"] for e in events if e.get("action") == "capture")
    # Put the lane in a state where NO segment is held (an open channel that is only
    # listening). `ptt_down` alone already leaves the segment held, so asserting it after
    # "transcribing" proved nothing: it passed even if that branch did nothing (MAC-037).
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "audio_state", "state": "listening"})
    assert not ctrl.audio.segment_active("cli")
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "audio_state", "state": "transcribing"})
    assert ctrl.audio.segment_active("cli"), "transcribing must hold the reply until the transcript lands"
    assert ctrl.audio.capture_owner() == ("cli", "native")
    assert ctrl.lanes["cli"].voice_state == "transcribing"
    called = []
    ctrl.audio.on_transcript = lambda *args: called.append(args)
    ctrl.bump_epoch("cli", "pane changed")
    result = bridge.dispatcher.call(bridge.command, ctrl, {"action": "transcript", "text": "must not send", "tag": tag})
    assert not result["ok"] and not called
    assert "conversation changed" in result["error"]
    assert ctrl.audio.capture_owner() is None and not ctrl.audio.segment_active("cli")   # released


def test_current_transcript_reuses_shared_flow_callback_and_releases_capture(native):
    bridge, ctrl, events = native
    bridge.dispatcher.call(ctrl.ptt_down, "cli")
    tag = next(e["tag"] for e in events if e.get("action") == "capture")
    called = []
    ctrl.audio.on_transcript = lambda *args: called.append(args)
    result = bridge.dispatcher.call(bridge.command, ctrl, {"action": "transcript", "text": "hello", "tag": tag})
    assert result["ok"] and called[0][1] == "hello"
    assert ctrl.audio.capture_owner() is None


def test_cancel_marks_speech_token_cancelled_and_emits_native_stop(native):
    bridge, ctrl, events = native
    ctrl.voice_settings = {"tts_engine": "kokoro"}
    ctrl.sidecar_voice_id = lambda _engine: "af_heart"
    bridge.dispatcher.call(ctrl.audio.speak, "cli", "test")
    held = ctrl.audio._speaking["cli"]
    bridge.dispatcher.call(ctrl.audio.cancel_speak, "cli")
    assert held["cancel"].is_set() and "cli" not in ctrl.audio._speaking
    assert any(e.get("action") == "cancel_speech" for e in events)


def test_mac_socket_checks_same_uid_and_rejects_unallowlisted_commands(tmp_path, socket_root,
                                                                       monkeypatch):
    from heads.platform.darwin import bridge
    from heads.platform.darwin.bridge import MacControlServer
    from heads.platform.darwin.control import activation_socket_path
    from heads.ipc import send_request
    long_state = str(tmp_path / ("a" * 90))
    path = activation_socket_path(long_state, create=True)
    assert Path(path).parent.parent == socket_root            # NOT the shared /tmp folder
    assert len(os.fsencode(path)) < 100
    handled = []
    server = MacControlServer(path, lambda req: handled.append(req) or {"ok": True, "mode": req["cmd"]})
    assert server.start()
    try:
        assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600
        assert stat.S_IMODE(Path(path).parent.stat().st_mode) == 0o700
        assert send_request(path, {"cmd": "station"})["ok"]
        assert len(handled) == 1
        assert not server.dispatch(b'{"cmd":"exec","text":"arbitrary shell"}')["ok"]
        one, two = socket.socketpair()
        with one, two:
            assert server._peer_ok(one)
            # A peer that is not this user: refused. (The kernel reports the peer's real uid;
            # "someone else" is simulated by making the SERVER believe it runs as another user.)
            real_uid = os.getuid()
            with monkeypatch.context() as other_user:
                other_user.setattr(bridge.os, "getuid", lambda: real_uid + 1)
                assert not server._peer_ok(one)
                # ...and end to end over the real socket: answered with a refusal, and the
                # request never reaches the handler.
                reply = send_request(path, {"cmd": "station"})
                assert reply.get("ok") is False and "refused" in str(reply.get("error"))
        assert len(handled) == 1
    finally:
        server.stop()


def test_existing_unrelated_app_is_never_overwritten(tmp_path, monkeypatch):
    from heads.platform.darwin import control
    monkeypatch.setenv("HOLO_MAC_APP_DIR", str(tmp_path))
    app = tmp_path / "HologramChat.app"
    app.mkdir()
    (app / "user-data").write_text("preserve")
    with pytest.raises(RuntimeError, match="unrelated"):
        control.install()
    assert (app / "user-data").read_text() == "preserve"


def test_ptt_autorepeat_is_one_hold_and_does_not_restart_capture(native):
    bridge, ctrl, events = native
    bridge.dispatcher.call(ctrl.ptt_down, "cli", "key")
    epoch = ctrl.epoch("cli")
    bridge.dispatcher.call(ctrl.ptt_down, "cli", "key")
    assert ctrl.epoch("cli") == epoch, "a repeat must not invalidate the held utterance"
    assert sum(e.get("action") == "capture" for e in events) == 1


def test_ptt_inside_open_channel_marks_channel_for_resume(native):
    bridge, ctrl, events = native
    ctrl.lanes["cli"].channel_on = True
    bridge.dispatcher.call(ctrl.ptt_down, "cli")
    capture = [e for e in events if e.get("action") == "capture"][-1]
    assert capture["channel"] is False and capture["resume_channel"] is True


def test_send_validates_attachment_ids(native):
    bridge, ctrl, events = native
    sent = []
    ctrl.flow = type("F", (), {"typed_send": lambda self, lane, text, attachment_ids: sent.append(attachment_ids)})()
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "send", "text": "hi", "attachments": ["att_1.png"]})
    assert sent == [["att_1.png"]]
    for bad in (["../../etc/passwd"], ["x"] * 9, "att_1", [1]):
        with pytest.raises(ValueError):
            bridge.dispatcher.call(bridge.command, ctrl, {"action": "send", "text": "hi", "attachments": bad})


def test_attach_requires_a_selected_pane_and_a_local_image(native, tmp_path):
    bridge, ctrl, events = native
    with pytest.raises(ValueError, match="live agent session"):
        bridge.dispatcher.call(bridge.command, ctrl, {"action": "attach", "path": "/tmp/x.png"})
    ctrl.lanes["cli"].pane_id = "pane-1"
    text = tmp_path / "notes.txt"
    text.write_text("not an image")
    for bad in (str(text), "relative.png", str(tmp_path / "missing.png")):
        with pytest.raises(ValueError):
            bridge.dispatcher.call(bridge.command, ctrl, {"action": "attach", "path": bad})


def test_attachment_upload_for_a_changed_pane_is_discarded_not_attached(native, tmp_path):
    import threading
    bridge, ctrl, events = native
    ctrl.lanes["cli"].pane_id = "pane-1"
    image = tmp_path / "shot.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    gate, discarded = threading.Event(), []

    class Client:
        def upload_attachment(self, pane, data, name, gesture):
            gate.wait(5)
            return True, {"id": "att_9"}

        def discard_attachment(self, pane, att):
            discarded.append((pane, att))
    ctrl.client = Client()
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "attach", "path": str(image), "local_id": "c1"})
    ctrl.lanes["cli"].pane_id = "pane-2"
    gate.set()
    for _ in range(100):
        if any(e.get("event") == "attachment" for e in events) and discarded:
            break
        __import__("time").sleep(0.05)
    result = next(e for e in events if e.get("event") == "attachment")
    assert result["ok"] is False and discarded == [("pane-1", "att_9")]


def test_loopback_only_service_urls(native):
    bridge, ctrl, events = native
    for bad in ("http://example.com:8131", "http://user:pw@127.0.0.1:8131", "file:///etc/passwd",
                "http://127.0.0.1.evil.test:8131"):
        cfg = {"observatory_base": bad, "sidecar_base": "http://127.0.0.1:8178",
               "router_base": "http://127.0.0.1:8090"}
        with pytest.raises(ValueError):
            bridge._loopback_only(cfg)
    bridge._loopback_only({"observatory_base": "http://[::1]:8131", "sidecar_base": "http://localhost:8178",
                           "router_base": "http://127.0.0.1:8090"})


def test_dispatcher_timeout_true_rearms_after_interval_not_busy_loop():
    """A repeating timeout is re-armed after its INTERVAL, and `source_remove` stops it.

    Rewritten 2026-11-11 (MAC-037): this counted calls inside a fixed 0.45 s window (2..6),
    which a loaded machine can miss in either direction. A timer never fires early, so the
    load-proof statement of "not a busy loop" is the GAP between consecutive calls.
    """
    import time
    from heads.platform.darwin.dispatch import Dispatcher
    d = Dispatcher()
    calls = []
    interval = 0.1
    token = d.timeout_add(interval * 1000, lambda: calls.append(time.monotonic()) or True)
    deadline = time.monotonic() + 10
    while len(calls) < 4 and time.monotonic() < deadline:
        time.sleep(0.01)
    d.source_remove(token)
    assert len(calls) >= 4, f"the repeating timeout fired only {len(calls)} time(s) in 10 s"
    gaps = [later - earlier for earlier, later in zip(calls, calls[1:])]
    assert min(gaps) >= interval * 0.8, f"re-queued without waiting its interval: gaps {gaps}"
    time.sleep(interval * 2)            # let a callback that was already queued finish
    count = len(calls)
    time.sleep(interval * 4)
    assert len(calls) == count, "source_remove must stop a repeating timeout"


def test_client_refuses_socket_directory_owned_by_someone_else_or_open(tmp_path, monkeypatch,
                                                                       socket_root):
    from heads.platform.darwin import control
    long_state = str(tmp_path / ("b" * 95))
    path = control.activation_socket_path(long_state, create=True)
    directory = Path(path).parent
    assert directory.parent == socket_root                    # NOT the shared /tmp folder
    assert control.activation_socket_path(long_state) == path # private + ours: accepted

    # 1. Open to others: any group/other permission bit refuses.
    for mode in (0o755, 0o750, 0o701):
        os.chmod(directory, mode)
        with pytest.raises(RuntimeError, match="Unsafe"):
            control.activation_socket_path(long_state)
    os.chmod(directory, 0o700)
    assert control.activation_socket_path(long_state) == path

    # 2. Owned by someone else. Without root a folder cannot be given away, so the CLIENT is
    # made to run "as" another user: the folder that user would look in exists, is 0700, and
    # belongs to us — i.e. to somebody who is not that user.
    real_uid = os.getuid()
    theirs = socket_root / f"hologramchat-{real_uid + 1}"
    theirs.mkdir(mode=0o700)
    with monkeypatch.context() as other_user:
        other_user.setattr(control.os, "getuid", lambda: real_uid + 1)
        with pytest.raises(RuntimeError, match="Unsafe"):
            control.activation_socket_path(long_state)
        with pytest.raises(RuntimeError, match="Unsafe"):      # the server side refuses too
            control.activation_socket_path(long_state, create=True)

    # 3. Not a real directory: a symlink to a private folder of ours is still refused.
    shutil.rmtree(directory)
    target = socket_root / "elsewhere"
    target.mkdir(mode=0o700)
    directory.symlink_to(target)
    with pytest.raises(RuntimeError, match="Unsafe"):
        control.activation_socket_path(long_state)

    # 4. Nothing there at all: a client has nothing to refuse (nobody can be listening).
    directory.unlink()
    assert control.activation_socket_path(long_state) == path
    assert not directory.exists()                              # ...and it did not create it


def test_toolchain_overlay_only_when_bridging_module_is_duplicated(tmp_path, monkeypatch):
    from heads.platform.darwin import toolchain
    monkeypatch.setenv("HOLO_MAC_MODULE_CACHE", str(tmp_path / "cache"))
    root = tmp_path / "usr"
    (root / "bin").mkdir(parents=True)
    include = root / "include" / "swift"
    include.mkdir(parents=True)
    compiler = root / "bin" / "swiftc"
    compiler.write_text("")
    (include / "bridging.modulemap").write_text("module SwiftBridging {\n header \"bridging\"\n}\n")
    argv, notes = toolchain.build_command(str(compiler), [Path("A.swift")], tmp_path / "out", tmp_path, sdk="/SDK")
    assert "-vfsoverlay" not in argv and not notes
    assert argv[argv.index("-sdk") + 1] == "/SDK"
    (include / "module.modulemap").write_text("module SwiftBridging {\n header \"bridging\"\n}\n")
    argv, notes = toolchain.build_command(str(compiler), [Path("A.swift")], tmp_path / "out", tmp_path, sdk="/SDK")
    overlay = json.loads(Path(argv[argv.index("-vfsoverlay") + 1]).read_text())
    entry = overlay["roots"][0]["contents"][0]
    assert entry["name"] == "module.modulemap" and Path(entry["external-contents"]).read_text() == ""
    assert (include / "module.modulemap").read_text().startswith("module SwiftBridging"), "never modified"
    assert notes and "left untouched" in notes[0]


def test_bridge_protocol_survives_stray_prints(tmp_path):
    """fd 1 belongs to the protocol; print() in shared code lands on stderr."""
    import subprocess
    code = ("import sys; from heads.platform.darwin import bridge as b; b._take_protocol_stdout(); "
            "print('stray'); b.emit({'event': 'ok'})")
    obs = Path(__file__).resolve().parents[2]
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          cwd=obs, env={**os.environ, "PYTHONPATH": str(obs),
                                        "XDG_STATE_HOME": str(tmp_path)}, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == '{"event": "ok"}' and "stray" in done.stderr


# --- MAC-038 (2026-11-12): Stop cancels the lane's native work before any provider key ---------

class _StopClient:
    """Records the server-gated stop door; ``order`` is shared with the flow to prove sequence."""

    def __init__(self, order, delivered=True, error=""):
        from heads.session import SendResult
        self.order, self.calls = order, []
        self.result = SendResult(delivered, delivered=delivered, error=error)

    def stop_pane(self, pane, hard=False):
        self.order.append("stop_pane")
        self.calls.append((pane, hard))
        return self.result


def _real_cancel_flow(ctrl, order):
    """The REAL ``VoiceFlow.cancel_native_lane`` on the real native controller and audio, without
    VoiceFlow's reply pollers and network threads (which a unit test must not start)."""
    from heads.voice_loop import VoiceFlow
    flow = VoiceFlow.__new__(VoiceFlow)
    flow.ctrl, flow.audio = ctrl, ctrl.audio
    flow._local_active_identity = {"local_llm": ("session", 3)}
    flow._local_inflight = {"local_llm": ("session", 3)}
    real = flow.cancel_native_lane

    def cancel(lane, reason="cancelled"):
        order.append("cancel")
        return real(lane, reason)
    flow.cancel_native_lane = cancel
    return flow


def _wait_for(predicate, seconds=5.0):
    import time
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _speaking(bridge, ctrl, lane):
    ctrl.voice_settings = {"tts_engine": "kokoro"}
    ctrl.sidecar_voice_id = lambda _engine: "af_heart"
    bridge.dispatcher.call(ctrl.audio.speak, lane, "an answer still being spoken")
    return ctrl.audio._speaking[lane]


def test_stop_on_the_local_model_cancels_its_work_and_sends_no_provider_key(native):
    bridge, ctrl, events = native
    order = []
    ctrl.client = _StopClient(order)
    ctrl.flow = _real_cancel_flow(ctrl, order)
    held = _speaking(bridge, ctrl, "local_llm")
    epoch = ctrl.epoch("local_llm")
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "stop", "lane": "local_llm"})
    # No `/api/heads/sessions//stop`: the local model has no pane and gets no key at all.
    assert ctrl.client.calls == [] and order == ["cancel"]
    # Its pending generation is forgotten and its epoch moved, so a late answer is dropped.
    assert "local_llm" not in ctrl.flow._local_inflight
    assert "local_llm" not in ctrl.flow._local_active_identity
    assert ctrl.epoch("local_llm") > epoch
    # Its speech is cancelled, and the app is told to stop playing it.
    assert held["cancel"].is_set() and "local_llm" not in ctrl.audio._speaking
    assert any(e.get("action") == "cancel_speech" and e.get("lane") == "local_llm" for e in events)
    assert ctrl.lanes["local_llm"].status == "local generation and speech cancelled"


def test_stop_on_an_agent_lane_cancels_capture_and_speech_before_the_server_stop(native):
    bridge, ctrl, events = native
    order = []
    ctrl.client = _StopClient(order, delivered=True)
    ctrl.flow = _real_cancel_flow(ctrl, order)
    ctrl.lanes["cli"].pane_id = "pane-1"
    held = _speaking(bridge, ctrl, "cli")
    bridge.dispatcher.call(ctrl.ptt_down, "cli")
    assert ctrl.audio.capture_owner() is not None
    epoch = ctrl.epoch("cli")
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "stop", "lane": "cli"})
    assert ctrl.audio.capture_owner() is None and not ctrl.audio.segment_active("cli")
    assert held["cancel"].is_set() and ctrl.epoch("cli") > epoch
    assert _wait_for(lambda: ctrl.lanes["cli"].status == "interrupt sent")
    assert order == ["cancel", "stop_pane"] and ctrl.client.calls == [("pane-1", False)]


def test_stop_reports_a_refused_stop_instead_of_claiming_stopped(native):
    bridge, ctrl, events = native
    order = []
    ctrl.client = _StopClient(order, delivered=False, error="pane is idle")
    ctrl.flow = _real_cancel_flow(ctrl, order)
    ctrl.lanes["cli"].pane_id = "pane-1"
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "stop", "lane": "cli"})
    assert _wait_for(lambda: "nothing sent" in ctrl.lanes["cli"].status)
    assert ctrl.lanes["cli"].status == "not PROCESSING (pane is idle) — nothing sent"


def test_stop_without_a_selected_session_sends_no_key(native):
    bridge, ctrl, events = native
    order = []
    ctrl.client = _StopClient(order)
    ctrl.flow = _real_cancel_flow(ctrl, order)
    ctrl.lanes["cli"].pane_id = ""
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "stop", "lane": "cli"})
    assert order == ["cancel"] and ctrl.client.calls == []
    assert "no session selected" in ctrl.lanes["cli"].status


# --- MAC-039 (2026-11-12): an "unconfirmed" refusal can be answered with Send anyway ------------

def test_refused_unconfirmed_send_reaches_the_app_with_its_acknowledgement(native):
    bridge, ctrl, events = native
    bridge.dispatcher.call(ctrl.composer_result, "cli", "hello", False,
                           "kept here — press “Send anyway”", "› try: fix the tests")
    bridge.dispatcher.call(ctrl.composer_result, "cli", "plain", False, "kept here", None)
    bridge.dispatcher.call(ctrl.composer_result, "cli", "hello", True, "", "stale")
    composer = [e for e in events if e.get("event") == "composer"]
    assert [(e["text"], e["sent"], e["ack"]) for e in composer] == [
        ("hello", False, "› try: fix the tests"),   # offer Send anyway with exactly this
        ("plain", False, None),                     # other refusals: nothing to confirm
        ("hello", True, None),                      # delivered: never offered again
    ]


def test_send_carries_the_acknowledgement_to_the_shared_guarded_send(native):
    bridge, ctrl, events = native
    sent = []
    ctrl.flow = type("F", (), {"typed_send": lambda self, lane, text, **kw: sent.append(kw)})()
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "send", "text": "hi"})
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "send", "text": "hi",
                                                  "composer_ack": "› try: fix the tests"})
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "send", "text": "hi", "composer_ack": ""})
    assert sent == [{"attachment_ids": []},
                    {"attachment_ids": [], "composer_ack": "› try: fix the tests"},
                    {"attachment_ids": [], "composer_ack": ""}]   # an empty box is a real answer
    for bad in (5, ["x"], {"a": 1}, "x" * 12001):
        with pytest.raises(ValueError):
            bridge.dispatcher.call(bridge.command, ctrl, {"action": "send", "text": "hi",
                                                          "composer_ack": bad})


def test_the_app_offers_send_anyway_only_from_a_refusal_and_resends_with_it():
    """The Swift side has no unit-test harness here; the real proof is the compiled app. This
    pins the wiring the bridge relies on, so a later edit cannot silently drop it again."""
    root = Path(__file__).resolve().parents[1] / "platform" / "darwin"
    model = (root / "Model.swift").read_text(encoding="utf-8")
    views = (root / "Views.swift").read_text(encoding="utf-8")
    assert 'acks[lane] = data["ack"] as? String' in model
    assert 'fields["composer_ack"] = ack' in model
    assert "func sendAnyway(_ lane: String)" in model
    assert 'Button("Send anyway") { model.sendAnyway(id) }' in views
    assert "if model.acks[id] != nil" in views


def test_station_scene_sends_the_chosen_background_file_and_its_veil(native):
    """2026-11-24: the Mac Station painted a flat colour; it now gets the Linux scene."""
    bridge, ctrl, events = native
    from heads import themes
    scene = ctrl.snapshot()["backdrop"]
    assert scene["key"] == "bridge"
    assert scene["image"] == str(bridge.ASSET_DIR / "bg_command_center.jpg")
    assert Path(scene["image"]).is_file()
    assert [c["key"] for c in scene["choices"]] == list(themes.BACKGROUNDS)
    assert scene["has_custom"] is False
    # linear veil, two stops spread evenly: rgba(8,12,20,0.22) → rgba(8,12,20,0.70)
    assert scene["veil"]["kind"] == "linear"
    assert scene["veil"]["stops"] == [[8 / 255, 12 / 255, 20 / 255, 0.22, 0.0],
                                      [8 / 255, 12 / 255, 20 / 255, 0.70, 1.0]]
    for key in themes.BACKGROUNDS:
        if key == "custom":
            continue
        ctrl.cfg["ui"]["background"] = key
        scene = ctrl.snapshot()["backdrop"]
        if key == "orchid":
            assert scene["image"] == ""
        else:
            assert Path(scene["image"]).is_file(), key
        assert all(len(s) == 5 and 0 <= s[4] <= 1 for s in scene["veil"]["stops"]), key
    ctrl.cfg["ui"]["background"] = "glacier"
    veil = ctrl.snapshot()["backdrop"]["veil"]
    assert veil["kind"] == "radial" and veil["center"] == [0.5, 0.22]
    assert [s[4] for s in veil["stops"]] == [0.0, 0.65, 1.0]


def test_background_command_saves_the_choice_and_refuses_bad_values(native):
    bridge, ctrl, events = native
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "background", "value": "sanctum"})
    assert ctrl.cfg["ui"]["background"] == "sanctum"
    assert json.loads(Path(ctrl.cfg.path).read_text())["ui"]["background"] == "sanctum"
    for bad in ("", "nope", "../etc"):
        with pytest.raises(ValueError):
            bridge.dispatcher.call(bridge.command, ctrl, {"action": "background", "value": bad})
    with pytest.raises(ValueError, match="custom background image first"):
        bridge.dispatcher.call(bridge.command, ctrl, {"action": "background", "value": "custom"})
    assert ctrl.cfg["ui"]["background"] == "sanctum"


def test_custom_background_is_copied_into_the_config_store_and_shown(native, tmp_path):
    bridge, ctrl, events = native
    src = tmp_path / "mine.png"
    src.write_bytes((bridge.ASSET_DIR / "hologramchat.png").read_bytes())
    for bad in ("relative.png", str(tmp_path / "missing.png"), str(tmp_path / "notes.txt")):
        with pytest.raises(ValueError):
            bridge.dispatcher.call(bridge.command, ctrl, {"action": "custom_background", "path": bad})
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "custom_background", "path": str(src)})
    stored = Path(ctrl.cfg["ui"]["custom_background"])
    assert stored.is_file() and stored.parent.name == "backgrounds" and stored != src
    scene = ctrl.snapshot()["backdrop"]
    assert scene["key"] == "custom" and scene["image"] == str(stored) and scene["has_custom"] is True


def test_the_station_draws_the_scene_instead_of_a_flat_colour():
    """Swift wiring for the scene (no Swift unit harness here; the compiled app is the proof)."""
    root = Path(__file__).resolve().parents[1] / "platform" / "darwin"
    model = (root / "Model.swift").read_text(encoding="utf-8")
    views = (root / "Views.swift").read_text(encoding="utf-8")
    assert 'if let scene = data["backdrop"] as? [String: Any] { applyBackdrop(scene) }' in model
    assert 'call("background", ["value": key])' in model
    assert ".background(Backdrop(model: model))" in views
    assert 'call("custom_background", ["path": url.path])' in views
    assert "Color(red: 0.025, green: 0.04, blue: 0.065)" not in views


# ---- Linux Station parity for the native Mac Station (2026-11-24) ----

def test_template_palette_reaches_the_app_and_the_choice_is_saved(native):
    bridge, ctrl, events = native
    from heads import themes
    look = ctrl.snapshot()["look"]
    assert look["key"] == "bridge" and [c["key"] for c in look["choices"]] == list(themes.THEMES)
    assert look["palette"]["acc"] == [56 / 255, 189 / 255, 248 / 255, 1.0]        # "#38bdf8"
    assert look["palette"]["card"] == [11 / 255, 16 / 255, 26 / 255, 0.80]
    for key in themes.THEMES:                                                     # every palette parses
        ctrl.cfg["ui"]["theme"] = key
        assert all(len(v) == 4 for k, v in ctrl.snapshot()["look"]["palette"].items() if k != "radius")
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "theme", "value": "orchid"})
    assert json.loads(Path(ctrl.cfg.path).read_text())["ui"]["theme"] == "orchid"
    with pytest.raises(ValueError):
        bridge.dispatcher.call(bridge.command, ctrl, {"action": "theme", "value": "nope"})


def test_earlier_shows_other_sessions_only_when_asked(native):
    bridge, ctrl, events = native
    from heads.transcript import Entry
    current = ctrl.session_for("cli")
    log = ctrl.transcript("cli").entries
    log.append(Entry(key="old", kind="reply", lane_id="cli", session_id="another-session", text="old"))
    log.append(Entry(key="new", kind="reply", lane_id="cli", session_id=current, text="new"))
    keys = lambda: [m["key"] for m in next(l for l in ctrl.snapshot()["lanes"] if l["id"] == "cli")["messages"]]
    assert keys() == ["new"]                       # no cross-session leak by default
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "earlier", "lane": "cli", "value": True})
    assert keys() == ["old", "new"]
    assert next(l for l in ctrl.snapshot()["lanes"] if l["id"] == "cli")["earlier"] is True


def test_abort_sends_the_hard_stop_after_cancelling_native_work(native):
    bridge, ctrl, events = native
    order = []
    ctrl.client = _StopClient(order)
    ctrl.flow = _real_cancel_flow(ctrl, order)
    ctrl.set_lane_pane("cli", "p1")
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "abort", "lane": "cli"})
    assert _wait_for(lambda: ctrl.client.calls)
    assert ctrl.client.calls == [("p1", True)] and order[:2] == ["cancel", "stop_pane"]
    assert _wait_for(lambda: bridge.dispatcher.call(lambda: ctrl.lanes["cli"].status) == "abort sent")


def test_voice_options_are_validated_and_early_end_is_not_offered_on_a_mac(native):
    bridge, ctrl, events = native
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "audio_option", "key": "follow_terminal", "value": False})
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "audio_option", "key": "max_utterance_s", "value": 600})
    saved = json.loads(Path(ctrl.cfg.path).read_text())["audio"]
    assert saved["follow_terminal"] is False and saved["max_utterance_s"] == 600
    for key, value in (("max_utterance_s", 601), ("max_utterance_s", True), ("follow_terminal", "yes"),
                       ("early_end", False), ("input_device", "x")):
        with pytest.raises(ValueError):
            bridge.dispatcher.call(bridge.command, ctrl, {"action": "audio_option", "key": key, "value": value})


def test_capture_carries_the_configured_voice_threshold(native):
    bridge, ctrl, events = native
    ctrl.cfg["audio"]["vad_on_rms"] = 0.035
    bridge.dispatcher.call(ctrl.ptt_down, "cli")
    capture = next(e for e in events if e.get("action") == "capture")
    assert capture["vad_on_rms"] == 0.035 and capture["max_seconds"] == ctrl.cfg["audio"]["max_utterance_s"]


def test_opening_the_station_with_every_head_hidden_shows_the_agent_head(native):
    bridge, ctrl, events = native
    for lid in ("cli", "local_llm"):
        ctrl.cfg.lane(lid)["visible"] = False
    bridge.dispatcher.call(ctrl._native_mode, "heads", "test", "")
    assert not ctrl.cfg.lane("cli")["visible"]     # floating heads: all hidden stays all hidden
    bridge.dispatcher.call(ctrl._native_mode, "station", "test", "")
    assert ctrl.cfg.lane("cli")["visible"] is True and not ctrl.cfg.lane("local_llm")["visible"]


def test_a_refused_voice_settings_save_is_reported(native):
    bridge, ctrl, events = native
    ctrl.save_speech_settings = lambda settings, on_done=None: on_done(False, "unknown engine")
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "speech_settings", "settings": {"tts_engine": "x"}})
    assert ctrl.lanes["cli"].status == "voice settings not saved: unknown engine"


def test_spawn_local_and_thinking_need_the_lab(native):
    bridge, ctrl, events = native
    for action in ({"action": "spawn_local"}, {"action": "thinking", "value": True}):
        with pytest.raises(ValueError, match="LAB page"):
            bridge.dispatcher.call(bridge.command, ctrl, action)


def test_the_station_header_matches_the_linux_one():
    """Swift wiring for the Linux header and lane controls (the compiled app is the real proof)."""
    views = (Path(__file__).resolve().parents[1] / "platform" / "darwin" / "Views.swift").read_text(encoding="utf-8")
    for piece in ('("conversation", "Conversation"), ("settings", "Settings")',
                  '("cli", "Coding agent"), ("both", "Both"), ("local_llm", "Local LLM")',
                  'Text("Template")', 'Text("BG")', 'Label("Image", systemImage: "photo")',
                  '"Observatory up"', '"Voice up"', '"Mic ready"', '"Speaker ready"', 'Text("＋ Spawn")',
                  '"Mute voice"', '"Back to heads"', 'Button("Quit") { model.quit() }',
                  'model.call("abort", ["lane": id])', 'Toggle("earlier"', '"listen_entry"',
                  'Button("Restart heads") { model.call("restart_heads") }'):
        assert piece in views, piece
    assert 'Toggle("Local model head"' not in views     # replaced by the Heads switch


def test_choosing_another_session_rebaselines_the_reply_watcher_like_linux(native):
    """2026-11-24: a reply in a newly chosen/spawned session was never spoken on the Mac,
    because the watcher was not re-baselined (Linux calls flow.note_selection_changed)."""
    bridge, ctrl, events = native
    noted = []
    ctrl.flow = type("F", (), {"note_selection_changed": lambda self, lane: noted.append(lane)})()
    ctrl.terminals = [{"pane_id": "p1"}, {"pane_id": "p2"}]
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "select", "lane": "cli", "pane": "p1"})
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "select", "lane": "cli", "pane": "p1"})
    bridge.dispatcher.call(bridge.command, ctrl, {"action": "select", "lane": "cli", "pane": "p2"})
    assert noted == ["cli", "cli"]                  # once per real change, not for a re-select
    assert ctrl.lanes["cli"].pane_id == "p2" and ctrl.cfg.lane("cli")["pane_id"] == "p2"

"""Screenshot paste/drop into agent chat — the shared backend (train run 2026-10-25_0002).

Covers the attachment store (validation, limits, permissions, ownership, retention), the Phase-0
adapter table, the upload/thumbnail routes, and the image turn through the REAL send route down
to ptyd's REAL InputLedger: the server builds the line, a prefilled composer or a disabled CLI is
refused before any byte is written, a double send types the images once, and the committed event
is one ``observatory_sendbox`` event with ``mixed`` False.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))

PANE = "9f00aa11bb22"
WIDTH = 60
RULE = "─" * WIDTH
REPO = Path(__file__).resolve().parents[2]


def png(w=40, h=30, colour=(200, 30, 30), fmt="PNG", **kw) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(buf, fmt, **kw)
    return buf.getvalue()


def claude_screen(composer_body: str = "") -> str:
    return "\n".join(["● Earlier answer text", "", RULE, f"> {composer_body}".ljust(WIDTH),
                      RULE, "  ? for shortcuts"])


@pytest.fixture(autouse=True)
def _on_a_qualified_os(monkeypatch):
    """The send/upload behaviour tests run as if on Linux, the OS the table was qualified on, so
    the macOS/Windows CI exercises the same logic. The OS gate has its own tests below."""
    from attachment_store import adapters
    real = adapters.os_reason
    monkeypatch.setattr(adapters, "os_reason", lambda os_name=None: real(os_name or "linux"))


# ------------------------------------------------------------------ store: validation + limits


def test_accepts_png_jpeg_and_static_webp():
    from attachment_store import store
    assert store.validate(png())["fmt"] == "png"
    assert store.validate(png(fmt="JPEG"))["fmt"] == "jpeg"
    info = store.validate(png(fmt="WEBP"))
    assert info["fmt"] == "webp" and (info["width"], info["height"]) == (40, 30)
    thumb = Image.open(io.BytesIO(info["thumb"]))
    assert thumb.format == "PNG" and max(thumb.size) <= store.THUMB_EDGE


@pytest.mark.parametrize("data,status", [
    (b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", 415),
    (b"<!doctype html><script>alert(1)</script>", 415),
    (b"GIF89a" + b"\x00" * 40, 415),
    (b"\x89PNG\r\n\x1a\n" + b"garbage" * 20, 422),            # forged: PNG magic, no PNG
    (b"", 400),
])
def test_refuses_non_images_and_forged_files(data, status):
    from attachment_store import store
    with pytest.raises(store.AttachmentError) as exc:
        store.validate(data)
    assert exc.value.status == status


def test_refuses_truncated_png_and_mismatched_signature():
    from attachment_store import store
    good = png(400, 300, colour=(1, 2, 3))
    noisy = Image.effect_noise((300, 300), 60).convert("RGB")
    buf = io.BytesIO()
    noisy.save(buf, "PNG")
    data = buf.getvalue()
    with pytest.raises(store.AttachmentError) as exc:
        store.validate(data[: len(data) // 2])
    assert exc.value.status == 422
    jpeg_magic_png_body = b"\xff\xd8\xff" + good[3:]
    with pytest.raises(store.AttachmentError):
        store.validate(jpeg_magic_png_body)


def test_refuses_animation():
    from attachment_store import store
    frames = [Image.new("RGB", (20, 20), c) for c in ((255, 0, 0), (0, 255, 0))]
    for fmt in ("PNG", "WEBP"):
        buf = io.BytesIO()
        frames[0].save(buf, fmt, save_all=True, append_images=frames[1:], duration=100, loop=0)
        with pytest.raises(store.AttachmentError) as exc:
            store.validate(buf.getvalue())
        assert exc.value.status == 415 and "animated" in str(exc.value)


def test_byte_pixel_and_edge_limits_are_checked_before_decoding(monkeypatch):
    from attachment_store import store
    with pytest.raises(store.AttachmentError) as exc:
        store.validate(b"\x89PNG\r\n\x1a\n" + b"\0" * (store.MAX_BYTES + 1))
    assert exc.value.status == 413
    # 5000×4000 = 20 MP of one colour compresses to a few KB — a decompression bomb in miniature
    bomb = png(5000, 4000, colour=(0, 0, 0))
    assert len(bomb) < store.MAX_BYTES
    long_edge = png(8200, 10)
    loads = []
    monkeypatch.setattr(Image.Image, "load", lambda self: loads.append(1))
    with pytest.raises(store.AttachmentError) as exc:
        store.validate(bomb)
    assert exc.value.status == 413 and "MP" in str(exc.value)
    with pytest.raises(store.AttachmentError) as exc:
        store.validate(long_edge)
    assert exc.value.status == 413 and "8192" in str(exc.value)
    assert loads == [], "the limits refused on the header, before any pixel was decoded"


# ------------------------------------------------------------------ store: layout + lifecycle


def test_store_layout_permissions_and_generated_names(tmp_path):
    from attachment_store import store
    att = store.save(PANE, "1718524530", png(), name="../../etc/passwd my shot.png",
                     surface="live", gesture="paste")
    root = Path(os.environ["OBSERVATORY_ATTACHMENTS_DIR"])
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
    assert files == [f"{PANE}/1718524530/{att['id']}.json", f"{PANE}/1718524530/{att['id']}.png",
                     f"{PANE}/1718524530/{att['id']}.thumb.png"]
    assert att["name"] == "passwd my shot.png", "the user's name is a label, never a path"
    for p in root.rglob("*"):
        if os.name == "nt":
            break   # POSIX permission bits: Windows has no 0o700/0o600 (ACLs guard the store)
        mode = stat.S_IMODE(p.stat().st_mode)
        assert mode == (0o700 if p.is_dir() else 0o600), (p, oct(mode))
    assert "path" not in att and "_dir" not in att


def test_store_refuses_a_root_inside_a_git_checkout(monkeypatch, tmp_path):
    from attachment_store import store
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("OBSERVATORY_ATTACHMENTS_DIR", str(repo / "attachments"))
    with pytest.raises(store.AttachmentError) as exc:
        store.save(PANE, "1", png())
    assert "inside a git checkout" in str(exc.value)
    assert not list((repo / "attachments").rglob("*.png"))


def test_default_root_is_xdg_data_home_outside_the_repo(monkeypatch, tmp_path):
    import observatory.platform
    from attachment_store import store
    monkeypatch.setattr(observatory.platform, "current_os", lambda: "linux")
    monkeypatch.delenv("OBSERVATORY_ATTACHMENTS_DIR")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert store.root() == tmp_path / "xdg" / "agent-observatory" / "attachments"
    monkeypatch.delenv("XDG_DATA_HOME")
    assert store.root() == Path.home() / ".local/share/agent-observatory/attachments"
    assert REPO not in store.root().parents


def test_default_data_home_is_each_os_own_per_user_dir(monkeypatch, tmp_path):
    from attachment_store import store
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    home = Path(os.path.expanduser("~"))
    assert store.data_home("linux") == home / ".local" / "share"
    assert store.data_home("darwin") == home / "Library" / "Application Support"
    assert store.data_home("windows") == home / "AppData" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert store.data_home("windows") == tmp_path / "local"          # never the roaming APPDATA
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert store.data_home("darwin") == tmp_path / "xdg"             # an exported XDG wins on macOS
    assert store.data_home("windows") == tmp_path / "local"          # ... but not on Windows
    monkeypatch.setenv("OBSERVATORY_ATTACHMENTS_DIR", str(tmp_path / "pinned"))
    assert store.root() == tmp_path / "pinned"                       # the override beats every OS


def test_image_paste_is_off_on_an_os_the_table_was_not_qualified_on():
    from attachment_store import adapters
    assert adapters.table()["qualified_os"] == ["linux"]
    row = {"agent_kind": "claude", "session": "claude"}
    assert adapters.support(row, os_name="linux")["enabled"]
    for os_name, label in (("darwin", "macOS"), ("windows", "Windows")):
        sup = adapters.support(row, os_name=os_name)
        assert not sup["enabled"] and sup["max_images"] is None
        assert sup["reason"].startswith(f"image paste is not qualified on {label} yet")
        assert "proven on Linux only" in sup["reason"]
        assert adapters.check(sup, ["/a.png"], "what is this") == sup["reason"]


def test_thumbnail_is_served_to_the_owning_pane_only():
    from attachment_store import store
    att = store.save(PANE, "1", png())
    assert store.thumbnail(att["id"], PANE)[:8] == b"\x89PNG\r\n\x1a\n"
    assert store.thumbnail(att["id"], "someotherpane") is None
    assert store.thumbnail("../../etc/passwd", PANE) is None
    assert store.thumbnail("0" * 24, PANE) is None


def test_claim_is_all_or_nothing_and_single_use():
    from attachment_store import store
    a, b = store.save(PANE, "1", png()), store.save(PANE, "1", png(colour=(0, 0, 255)))
    other = store.save("otherpane01", "1", png())
    with pytest.raises(store.AttachmentError):
        store.claim(PANE, [a["id"], other["id"]])           # another pane's image
    assert store.get(a["id"])["state"] == "staged", "a refused claim changed nothing"
    paths = store.claim(PANE, [b["id"], a["id"]])
    assert [Path(p).name for p in paths] == [f"{b['id']}.png", f"{a['id']}.png"], "order kept"
    with pytest.raises(store.AttachmentError) as exc:
        store.claim(PANE, [a["id"]])                         # the double Enter
    assert exc.value.status == 409 and "already sent" in str(exc.value)
    store.release([a["id"], b["id"]])
    assert store.get(a["id"])["state"] == "staged"
    store.claim(PANE, [a["id"]])
    store.mark_sent([a["id"]], input_seq=7)
    m = store.get(a["id"])
    assert m["state"] == "sent" and m["input_seq"] == 7
    with pytest.raises(store.AttachmentError):
        store.claim(PANE, [a["id"]])
    with pytest.raises(store.AttachmentError):
        store.claim(PANE, [b["id"]] * 2)
    with pytest.raises(store.AttachmentError):
        store.claim(PANE, [store.save(PANE, "1", png())["id"]
                           for _ in range(store.MAX_PER_TURN + 1)])


def test_retention_sweeps_stale_drafts_and_keeps_sent_images_14_days():
    from attachment_store import store
    staged = store.save(PANE, "1", png())
    sent = store.save(PANE, "1", png())
    store.claim(PANE, [sent["id"]])
    store.mark_sent([sent["id"]], input_seq=1)
    now = time.time()
    assert store.sweep(now=now + 3600) == {"staged": 0, "sent": 0}
    assert store.sweep(now=now + 25 * 3600) == {"staged": 1, "sent": 0}
    assert store.get(staged["id"]) is None and store.get(sent["id"])["state"] == "sent"
    assert store.sweep(now=now + 14 * 24 * 3600 + 60) == {"staged": 0, "sent": 0}
    assert store.sweep(now=now + 30 * 24 * 3600 - 60) == {"staged": 0, "sent": 0}
    assert store.sweep(now=now + 30 * 24 * 3600 + 60) == {"staged": 0, "sent": 1}


def test_discard_removes_only_a_staged_upload_of_that_pane():
    from attachment_store import store
    att = store.save(PANE, "1", png())
    assert store.discard(att["id"], "otherpane01") is False
    assert store.discard(att["id"], PANE) is True and store.get(att["id"]) is None


# ------------------------------------------------------------------ the Phase-0 adapter table


EIGHT = ("claude", "hermes", "qwen", "codex", "agy", "opencode", "kimi", "grok")


def test_adapter_table_covers_all_eight_clis_with_evidence():
    from attachment_store import adapters
    t = adapters.table()
    evidence = REPO / "agent_observatory" / t["evidence_dir"]
    if not evidence.is_dir():
        pytest.skip("the image-turn probe evidence is an internal record that the public tree does not ship")
    assert set(EIGHT) <= set(t["clis"])
    for cli in EIGHT:
        row = t["clis"][cli]
        assert (evidence / row["evidence"]).is_file(), cli
        if row["enabled"]:
            assert row["line"] in ("paths_then_caption", "caption_then_paths")
            assert row["delivery"] in t["delivery_classes"]
            # no per-agent count: a row records one only if that CLI FAILED the 20-image test
            assert "max_images" not in row or 1 <= row["max_images"] < 20
        else:
            assert row["reason"], cli
    for cli in ("claude", "hermes", "qwen"):
        assert t["clis"][cli]["enabled"], cli
    assert t["clis"]["hermes"]["line"] == "caption_then_paths"
    assert not t["clis"]["kimi"]["enabled"]


def test_support_lookup_by_agent_kind_and_label():
    from attachment_store import adapters
    sup = adapters.support({"agent_kind": "claude", "session": "claude"})
    assert sup["enabled"] and sup["cli"] == "claude" and sup["delivery"] == "tool_read"
    assert adapters.support({"agent_kind": "antigravity", "session": "antigravity"})["cli"] == "agy"
    kimi = adapters.support({"agent_kind": "kimi", "session": "kimi"})
    assert not kimi["enabled"] and kimi["reason"].startswith("image paste not supported for kimi yet")
    shell = adapters.support({"agent_kind": "shell", "session": "bash"})
    assert not shell["enabled"] and shell["reason"] == "image paste not supported for shell yet"
    local = adapters.support({"agent_kind": "claude", "session": "strata-qwen38"})
    assert not local["enabled"] and "only claude's own model" in local["reason"]


def test_build_line_shapes():
    from attachment_store import adapters
    p = ["/s/a.png", "/s/b.png"]
    assert adapters.build_line("claude", p, " what is this? ") == "/s/a.png /s/b.png what is this?"
    assert adapters.build_line("claude", p[:1], "") == "/s/a.png"
    assert adapters.build_line("hermes", p[:1], "read it") == "read it /s/a.png"
    hermes = adapters.support({"agent_kind": "hermes", "session": "hermes"})
    assert "needs a few words" in adapters.check(hermes, p[:1], "  ")
    assert "reads at most 1 image per message" in adapters.check(hermes, p, "two")   # its recorded limit
    assert adapters.check(hermes, ["/s/my shot.png"], "x") == "", "qualified with a spaced path"
    unqualified = dict(adapters.table()["clis"]["codex"], path_whitespace_ok=False)
    monkeypatched = dict(adapters.table(), clis=dict(adapters.table()["clis"], codex=unqualified))
    adapters.table.cache_clear()
    try:
        import attachment_store.adapters as mod
        orig = mod.table
        mod.table = lambda: monkeypatched
        codex = mod.support({"agent_kind": "codex", "session": "codex"})
        assert mod.check(codex, ["/s/my shot.png"], "x").startswith("the attachment store path")
    finally:
        mod.table = orig
    claude = adapters.support({"agent_kind": "claude", "session": "claude"})
    assert adapters.check(claude, p, "") == ""


# ------------------------------------------------------------------ the routes


@pytest.fixture
def rows(monkeypatch):
    from observatory import holo_terminal
    rows = [{"pane_id": PANE, "addr": PANE, "command": "claude", "agent_kind": "claude",
             "session": "claude", "title": "claude", "alive": True},
            {"pane_id": "kimipane0001", "command": "kimi", "agent_kind": "kimi",
             "session": "kimi", "alive": True}]
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: rows)
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: rows)
    return rows


@pytest.fixture
def client(rows, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.attachments import attachments_router
    from observatory import ptyd_client
    from runtime.request_guard import LoopbackGuard
    monkeypatch.setattr(ptyd_client, "input_log",
                        lambda sid, after=0: {"session_started_at": 1718524530.25})
    app = FastAPI()
    app.add_middleware(LoopbackGuard)
    app.include_router(attachments_router)
    return TestClient(app, base_url="http://127.0.0.1:8131")


def upload(client, pane=PANE, files=None, **kw):
    files = files if files is not None else [("files", ("shot.png", png(), "image/png"))]
    return client.post(f"/api/pane/{pane}/attachments?surface=live&gesture=paste", files=files,
                       **kw)


def test_upload_returns_ids_and_thumbnail_and_never_touches_a_pty(client, monkeypatch):
    from observatory import actions, ptyd_client
    monkeypatch.setattr(actions, "send_to_pane_by_id",
                        lambda *a, **k: pytest.fail("an upload must never write to a pane"))
    monkeypatch.setattr(ptyd_client, "_c", lambda: pytest.fail("no ptyd write on upload"))
    r = upload(client)
    assert r.status_code == 200, r.text
    att = r.json()["attachments"][0]
    assert set(att) >= {"id", "thumbnail_url", "mime", "bytes", "width", "height"}
    assert att["mime"] == "image/png" and "path" not in att
    t = client.get(att["thumbnail_url"])
    assert t.status_code == 200 and t.headers["content-type"] == "image/png"
    assert t.headers["x-content-type-options"] == "nosniff"
    assert client.get(f"/api/attachments/{att['id']}/thumbnail?pane_id=x").status_code == 404
    assert client.get(f"/api/attachments/{att['id']}/thumbnail").status_code == 404
    root = Path(os.environ["OBSERVATORY_ATTACHMENTS_DIR"])
    assert (root / PANE / "1718524530" / f"{att['id']}.png").is_file()


def test_upload_limits_and_forgeries_are_4xx(client):
    five = [("files", (f"{i}.png", png(), "image/png")) for i in range(5)]
    assert upload(client, files=five).status_code == 400
    svg = [("files", ("x.png", b"<svg/>", "image/png"))]
    assert upload(client, files=svg).status_code == 415
    bomb = [("files", ("b.png", png(5000, 4000), "image/png"))]
    assert upload(client, files=bomb).status_code == 413
    big = [("files", ("big.png", b"\x89PNG\r\n\x1a\n" + b"\0" * (5 * 1024 * 1024 + 10),
                      "image/png"))]
    assert upload(client, files=big).status_code == 413
    # one bad file refuses the whole request: nothing is stored
    mixed = [("files", ("ok.png", png(), "image/png")), ("files", ("bad.png", b"GIF89a", "x"))]
    assert upload(client, files=mixed).status_code == 415
    root = Path(os.environ["OBSERVATORY_ATTACHMENTS_DIR"])
    assert not list(root.rglob("*.png")) if root.exists() else True
    assert client.post(f"/api/pane/{PANE}/attachments", content=b"raw",
                       headers={"content-type": "image/png"}).status_code == 400


def test_upload_refused_for_disabled_cli_and_missing_pane(client):
    r = upload(client, pane="kimipane0001")
    assert r.status_code == 409 and r.json()["image_unsupported"]
    assert "image paste not supported for kimi yet" in r.json()["error"]
    assert upload(client, pane="gonepane0001").status_code == 404
    sup = client.get(f"/api/pane/{PANE}/image_support").json()
    assert sup["enabled"] and sup["cli"] == "claude" and sup["limits"]["max_per_turn"] == 20


def test_upload_keeps_the_host_origin_guard(client):
    r = upload(client, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post(f"/api/pane/{PANE}/attachments", headers={"Host": "evil.example"},
                    files=[("files", ("a.png", png(), "image/png"))])
    assert r.status_code in (400, 403)


# ------------------------------------------------------------------ the image turn (send route)


class _Resp:
    def __init__(self, body, status=200):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


@pytest.fixture
def pane(monkeypatch, tmp_path, rows):
    """A fake ptyd around a REAL PtySession (ledger + line_guard) — test_hologramchat_draft_guard's
    rig, guard-aware like the running ptyd."""
    from ptyd.input_ledger import InputLedger, is_human
    from ptyd.session import PtySession

    from chat_history import store as chat_store
    from observatory import actions, config, holo_terminal, line_mirror, ptyd_client
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    chat_store._DEDUP_CACHE.clear()

    sess = PtySession.__new__(PtySession)
    sess._input_ledger = InputLedger()
    sess._input_lock = None
    writes = []

    async def write_async(data, deadline=None):
        writes.append(bytes(data))
        return {"written": len(data), "dropped": 0, "complete": True}
    sess.write_async = write_async
    state = {"screen": claude_screen("")}

    def deliver(data, source, atomic, guard):
        async def run():
            sess._input_lock = asyncio.Lock()
            return await sess.deliver_input(data, source, atomic=atomic, line_guard=guard)
        return asyncio.run(run())

    class _Client:
        @staticmethod
        def post(url, json=None, timeout=None):
            body = json or {}
            data = base64.b64decode(body.get("data_b64", ""))
            src = str(body.get("source") or "")
            res = deliver(data, src if is_human(src) else None, bool(body.get("atomic")),
                          str(body.get("line_guard") or ""))
            out = {"ok": res["complete"], "written": res["written"], "dropped": res["dropped"],
                   "input_seq": res.get("input_seq", 0),
                   "input_events": res.get("input_events", []),
                   "session_started_at": 1718524530.0}
            for k in ("line_guard", "refused", "pending_chars", "pending_sources"):
                if k in res:
                    out[k] = res[k]
            return _Resp(out)

        @staticmethod
        def get(url, params=None):
            after = int((params or {}).get("after") or 0)
            out = {"ok": True, "seq": sess.input_seq(), "first_seq": sess.input_first_seq(),
                   "gap": 0, "session_started_at": 1718524530.0,
                   "events": sess.input_since(after)}
            out.update(sess.input_pending())
            return _Resp(out)

    monkeypatch.setattr(ptyd_client, "_c", lambda: _Client())
    monkeypatch.setattr(chat_store, "resolve_pane", lambda pid: {"pane_id": pid, "pid": 7,
                                                                 "created_at": 100.0})
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: state["screen"])
    monkeypatch.setattr(actions, "_verify_submit",
                        lambda pid, text, source, ledger, cmd="": {"submitted": True})
    monkeypatch.setattr(actions, "_PRE_ENTER_SETTLE_S", 0.01)
    line_mirror.reset(PANE)
    yield sess, state, writes, deliver
    line_mirror.reset(PANE)
    chat_store._DEDUP_CACHE.clear()


def send(payload):
    from api.pane_actions import api_pane_send
    resp = asyncio.run(api_pane_send(PANE, {"pane_id": PANE, **payload}))
    return resp.status_code, json.loads(resp.body)


def test_image_turn_builds_the_line_server_side_and_commits_one_clean_event(pane):
    from attachment_store import store
    sess, state, writes, _deliver = pane
    a = store.save(PANE, "1", png(), name="first.png")
    b = store.save(PANE, "1", png(colour=(0, 0, 255)), name="second.png")
    status, body = send({"text": "what do these show?", "enter": True,
                         "attachment_ids": [a["id"], b["id"]]})
    assert status == 200 and body["ok"] and body["submitted"], body
    pa = Path(store.get(a["id"])["_dir"]) / f"{a['id']}.png"
    pb = Path(store.get(b["id"])["_dir"]) / f"{b['id']}.png"
    evs = sess._input_ledger.since(0)
    assert len(evs) == 1
    assert evs[0]["text"] == f"{pa} {pb} what do these show?"
    assert evs[0]["source"] == "observatory_sendbox" and not evs[0].get("mixed")
    assert body["image_turn"] == {"cli": "claude", "delivery": "tool_read",
                                  "attachment_ids": [a["id"], b["id"]], "images": 2,
                                  "caption": "what do these show?"}
    assert body["line_ownership"] == "ptyd_line_guard", "image turns always take the line guard"
    assert store.get(a["id"])["state"] == "sent" and store.get(a["id"])["input_seq"] == evs[0]["seq"]


def test_double_send_types_the_images_once(pane):
    from attachment_store import store
    sess, state, writes, _deliver = pane
    a = store.save(PANE, "1", png())
    first = send({"text": "one", "enter": True, "attachment_ids": [a["id"]]})
    second = send({"text": "one", "enter": True, "attachment_ids": [a["id"]]})
    assert first[0] == 200 and second[0] == 409 and "already sent" in second[1]["error"]
    assert len(sess._input_ledger.since(0)) == 1


def test_image_only_turn_sends_just_the_path(pane):
    from attachment_store import store
    sess, *_ = pane
    a = store.save(PANE, "1", png())
    status, body = send({"text": "", "enter": True, "attachment_ids": [a["id"]]})
    assert status == 200
    assert sess._input_ledger.since(0)[0]["text"].endswith(f"{a['id']}.png")


def test_prefilled_cli_composer_is_refused_not_mixed_and_images_stay_staged(pane):
    from attachment_store import store
    sess, state, writes, deliver = pane
    deliver(b"half typed", "direct_terminal", False, "")
    state["screen"] = claude_screen("half typed")
    a = store.save(PANE, "1", png())
    n = len(writes)
    status, body = send({"text": "look", "enter": True, "attachment_ids": [a["id"]]})
    assert status == 409 and body["draft_conflict"] and body["sent"] is False
    assert len(writes) == n and sess._input_ledger.since(0) == []
    assert sess._input_ledger.pending() == "half typed", "never cleared by the server"
    assert store.get(a["id"])["state"] == "staged", "the draft's images can be sent later"


def test_disabled_cli_is_refused_before_any_write(pane, rows):
    from attachment_store import store
    from observatory import holo_terminal
    sess, state, writes, _ = pane
    a = store.save(PANE, "1", png())
    rows[0].update(agent_kind="kimi", command="kimi", session="kimi", title="kimi")
    status, body = send({"text": "look", "enter": True, "attachment_ids": [a["id"]]})
    assert status == 409 and body["image_unsupported"] and body["sent"] is False
    assert "image paste not supported for kimi yet" in body["error"]
    assert writes == [] and store.get(a["id"])["state"] == "staged"
    assert holo_terminal.list_panes()[0]["agent_kind"] == "kimi"


def test_foreign_or_unknown_ids_and_key_mixing_are_refused(pane):
    from attachment_store import store
    sess, state, writes, _ = pane
    other = store.save("otherpane01", "1", png())
    status, body = send({"text": "x", "enter": True, "attachment_ids": [other["id"]]})
    assert status == 409 and writes == []
    status, body = send({"text": "x", "enter": True, "attachment_ids": ["../../etc/passwd"]})
    assert status == 409 and writes == []
    status, body = send({"key": "enter", "attachment_ids": [other["id"]]})
    assert status == 400
    status, body = send({"text": "x", "enter": True, "attachment_ids": "abc"})
    assert status == 400 and writes == []


def test_text_only_callers_are_unchanged(pane):
    sess, state, writes, _ = pane
    status, body = send({"text": "plain words", "enter": True})
    assert status == 200 and "image_turn" not in body
    assert sess._input_ledger.since(0)[0]["text"] == "plain words"
    assert "line_ownership" not in body, "no draft guard unless asked for or an image turn"
    status, body = send({"text": "plain words", "enter": True, "attachment_ids": []})
    assert status == 200 and "image_turn" not in body


def test_image_turn_user_text_is_recorded_in_the_transcript(pane, tmp_path):
    from attachment_store import store
    sess, *_ = pane
    a = store.save(PANE, "1", png())
    status, body = send({"text": "caption here", "enter": True, "attachment_ids": [a["id"]]})
    assert status == 200 and not body.get("chat_history_skipped")
    text = "\n".join(p.read_text(encoding="utf-8") for p in (tmp_path / "chat_history").rglob("*.md"))
    assert "caption here" in text and f"{a['id']}.png" in text

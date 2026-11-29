"""The floating heads' own API (api/heads.py, docs/heads_api.md) and the one-copy rule.

Three properties, each a way the move into the Observatory could quietly go wrong:

  * every /api/heads route DELEGATES to the handler the old endpoint runs — the heads and /talk
    must never disagree on what "the latest reply" or "a guarded send" is, so api/heads.py may not
    grow reply/guard logic of its own;
  * the heads package calls ONLY that API (no stray /api/terminals, /api/pane/… in heads/);
  * nothing in the repo still imports or launches the old ``desktop_head`` package or the retired
    ``~/holo-head-station`` copy.
"""
from __future__ import annotations

import ast
import os
import re
import subprocess

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))     # agent_observatory/
REPO = os.path.dirname(ROOT)


@pytest.fixture(scope="module")
def client():
    import app
    return TestClient(app.app)


# (method, heads path, name of the delegated handler in api.heads, expected call args)
DELEGATED = [
    ("GET", "/api/heads/sessions", "api_terminals", ()),
    ("POST", "/api/heads/sessions", "api_terminal_new", ({"agent": "claude"},)),
    ("POST", "/api/heads/sessions/s-abc/send", "api_pane_send",
     ("s-abc", {"pane_id": "s-abc", "text": "hi", "enter": True})),
    ("POST", "/api/heads/sessions/s-abc/stop", "api_pane_stop",
     ("s-abc", {"pane_id": "s-abc", "hard": False})),
    ("GET", "/api/heads/sessions/s-abc/reply", "api_session_log_latest_reply", ("s-abc",)),
    ("GET", "/api/heads/sessions/s-abc/inputs?after=7", "api_pane_input_log", ("s-abc", 7)),
    ("GET", "/api/heads/sessions/s-abc/image_support", "api_image_support", ("s-abc",)),
    ("DELETE", "/api/heads/sessions/s-abc/attachments/att-9", "api_attachments_discard",
     ("s-abc", "att-9")),
    ("POST", "/api/heads/lab/session", "api_local_agent_lab", ()),
]


@pytest.mark.parametrize("method,path,handler,args", DELEGATED,
                         ids=[f"{m} {p}" for m, p, _, _ in DELEGATED])
def test_each_route_delegates_to_the_old_handler_unchanged(client, monkeypatch, method, path,
                                                           handler, args):
    from fastapi.responses import JSONResponse
    from api import heads
    calls = []

    async def fake(*a):
        calls.append(a)
        return JSONResponse({"from": handler, "marker": 41}, status_code=207)

    monkeypatch.setattr(heads, handler, fake)
    body = args[-1] if method == "POST" and args and isinstance(args[-1], dict) else None
    r = client.request(method, path, json=body)
    assert calls == [args], f"{path} must call {handler}{args!r} exactly once"
    assert r.status_code == 207 and r.json() == {"from": handler, "marker": 41}, \
        "the old handler's response must pass through untouched"


def test_the_attachment_upload_delegates_with_its_request_body_untouched(client, monkeypatch):
    """The Station's screenshot upload: the SAME handler as /api/pane/<id>/attachments, given the
    live request (multipart body read by the handler itself) and the surface/gesture query."""
    from fastapi.responses import JSONResponse
    from api import heads
    seen = []

    async def fake(addr, request, surface, gesture):
        seen.append((addr, surface, gesture, await request.body()))
        return JSONResponse({"from": "api_attachments_upload"}, status_code=207)

    monkeypatch.setattr(heads, "api_attachments_upload", fake)
    body = b"--b\r\nContent-Disposition: form-data; name=\"files\"; filename=\"x.png\"\r\n\r\nPNG\r\n--b--\r\n"
    r = client.post("/api/heads/sessions/s-abc/attachments?surface=station&gesture=paste",
                    content=body, headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert seen == [("s-abc", "station", "paste", body)]
    assert r.status_code == 207 and r.json() == {"from": "api_attachments_upload"}


def test_the_real_image_support_route_answers_exactly_like_the_old_one(client):
    a = client.get("/api/pane/no-such-pane/image_support")
    b = client.get("/api/heads/sessions/no-such-pane/image_support")
    assert (a.status_code, a.json()) == (b.status_code, b.json())


def test_lab_routes_delegate_and_say_so_when_the_lab_is_absent(client, monkeypatch):
    from api import heads

    class FakeLab:
        @staticmethod
        def api_lab_ping():
            return {"ready": True, "model": "m.gguf", "thinking": False}

        @staticmethod
        async def api_lab_thinking_set(req):
            return {"ok": True, "on": (await req.json())["on"]}

    monkeypatch.setattr(heads, "_lab", lambda: FakeLab)
    assert client.get("/api/heads/lab").json() == {"ready": True, "model": "m.gguf",
                                                   "thinking": False}
    assert client.post("/api/heads/lab/thinking", json={"on": True}).json() == {"ok": True,
                                                                                "on": True}
    monkeypatch.setattr(heads, "_lab", lambda: None)
    for method, path in (("GET", "/api/heads/lab"), ("POST", "/api/heads/lab/thinking")):
        r = client.request(method, path, json={"on": True} if method == "POST" else None)
        assert r.status_code == 503 and r.json()["ok"] is False


def test_lab_chat_streams_through_the_holy_chat_handler(client, monkeypatch):
    from fastapi.responses import StreamingResponse
    from api import heads
    seen = []

    async def fake_holy(req):
        seen.append(await req.json())

        async def gen():
            yield b'data: {"type": "delta", "content": "hi"}\n\n'
            yield b'data: {"type": "done"}\n\n'
        return StreamingResponse(gen(), media_type="text/event-stream")

    monkeypatch.setattr(heads, "api_holy_chat", fake_holy)
    r = client.post("/api/heads/lab/chat", json={"messages": [{"role": "user", "content": "x"}]})
    assert seen == [{"messages": [{"role": "user", "content": "x"}]}]
    assert r.headers["content-type"].startswith("text/event-stream")
    assert '"delta"' in r.text and '"done"' in r.text


def test_assignments_is_the_gallery_inventory_plus_the_canonical_speech_settings(client,
                                                                                monkeypatch):
    """The ONE addition to a delegated body: the speech settings ride in the same poll, so the
    Station never pairs a head's voice map with an engine from a different moment."""
    from fastapi.responses import JSONResponse
    from api import heads
    calls = []

    async def fake():
        calls.append(())
        return JSONResponse({"from": "api_talk_heads", "marker": 41}, status_code=207)

    monkeypatch.setattr(heads, "api_talk_heads", fake)
    monkeypatch.setattr(heads, "_voice_settings", lambda: {"ok": True, "tts_engine": "chatterbox"})
    r = client.get("/api/heads/assignments")
    assert calls == [()]
    assert r.status_code == 207 and r.json() == {
        "from": "api_talk_heads", "marker": 41,
        "voice_settings": {"ok": True, "tts_engine": "chatterbox"}}


def test_voice_routes_delegate_to_the_voice_service_and_the_settings_store(client,
                                                                         monkeypatch):
    from fastapi.responses import JSONResponse
    from api import heads
    seen = []

    async def engines():
        seen.append("engines")
        return JSONResponse({"from": "engines"}, status_code=207)

    async def action(engine, act, payload):
        seen.append((engine, act, payload))
        return JSONResponse({"from": "action"}, status_code=202)

    async def job(job_id):
        seen.append(("job", job_id))
        return {"from": "job"}

    monkeypatch.setattr(heads, "api_voice_engines", engines)
    monkeypatch.setattr(heads, "api_voice_engine_action", action)
    monkeypatch.setattr(heads, "api_voice_job", job)
    assert client.get("/api/heads/voice_engines").json() == {"from": "engines"}
    assert client.post("/api/heads/voice_engines/chatterbox/start",
                       json={"start_after": False}).status_code == 202
    assert client.get("/api/heads/voice_jobs/j-1").json() == {"from": "job"}
    assert seen == ["engines", ("chatterbox", "start", {"start_after": False}), ("job", "j-1")]


def test_voice_settings_write_goes_through_the_operator_store(client, monkeypatch, tmp_path):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    monkeypatch.setenv("OBSERVATORY_HOLO_NATIVE_CONFIG", str(tmp_path / "none.json"))
    r = client.post("/api/heads/voice_settings", json={"tts_engine": "chatterbox"})
    assert r.status_code == 200 and r.json()["tts_engine"] == "chatterbox"
    assert r.json()["updated_by"] == "station"
    assert client.get("/api/settings").json()["settings"]["holo"]["tts_engine"] == "chatterbox"
    bad = client.post("/api/heads/voice_settings", json={"tts_engine": "espeak"})
    assert bad.status_code == 400
    assert client.get("/api/heads/voice_settings").json()["tts_engine"] == "chatterbox"


def test_the_real_read_routes_answer_exactly_like_the_old_ones(client):
    """No mock: the assignment inventory (disk-backed, no ptyd) and the status dict are the SAME
    bytes through either door (assignments adds only its voice_settings key)."""
    a = client.get("/api/heads/assignments").json()
    assert "voice_settings" in a
    a.pop("voice_settings")
    assert a == client.get("/api/talk/heads").json()
    a = client.get("/api/heads/status").json()
    b = client.get("/api/head_station/status").json()
    for volatile in ("presentation",):
        a.pop(volatile, None), b.pop(volatile, None)
    assert a == b


def test_api_module_holds_no_reply_or_guard_logic_of_its_own():
    """Delegation only: api/heads.py must not read ptyd, the chat store or the session logs
    itself — that is how a second, drifting definition of 'the reply' would start."""
    src = open(os.path.join(ROOT, "api", "heads.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    imported = {(n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    for forbidden in ("observatory.ptyd_client", "chat_history", "observatory.actions",
                      "observatory.claude_transcript"):
        assert not any(m == forbidden or m.startswith(forbidden + ".") for m in imported), \
            f"api/heads.py imports {forbidden}: it must delegate, not re-implement"
    assert "ptyd_client" not in src


def test_index_lists_every_route_and_the_doc_documents_each_one(client):
    d = client.get("/api/heads").json()
    assert d["ok"] and d["api"] == "heads" and d["doc"] == "agent_observatory/docs/heads_api.md"
    routes = {(r["method"], r["path"]) for r in d["routes"]}
    assert ("POST", "/api/heads/sessions/{addr}/send") in routes
    assert ("POST", "/api/heads/restart") in routes and ("POST", "/api/heads/install") in routes
    doc = open(os.path.join(ROOT, "docs", "heads_api.md"), encoding="utf-8").read()
    for method, path in routes:
        assert f"{method} {path}" in doc, f"docs/heads_api.md must document `{method} {path}`"
    # and the doc records the voice decision with its measurement
    assert "Voice and the router stay direct" in doc


def test_restart_runs_this_checkouts_launcher_detached(client, monkeypatch):
    from api import heads
    spawned = []

    class P:
        pid = 4242

    def fake_popen(argv, **kw):
        spawned.append((argv, kw))
        return P()

    monkeypatch.setattr(heads.subprocess, "Popen", fake_popen)
    assert client.post("/api/heads/restart", json={"mode": "sideways"}).status_code == 400
    assert spawned == []
    r = client.post("/api/heads/restart", json={"mode": "station"})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["launcher_pid"] == 4242
    argv, kw = spawned[0]
    assert argv == [os.path.join(ROOT, "bin", "heads"), "restart", "--station"]
    assert kw["start_new_session"] is True, "the restart must outlive the request (and the app)"
    client.post("/api/heads/restart", json={})
    assert spawned[1][0] == [os.path.join(ROOT, "bin", "heads"), "restart"]


def test_install_runs_the_launcher_and_reports_its_json(client, monkeypatch):
    from api import heads
    ran = []

    def fake_run(argv, **kw):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout='{"launcher": "x"}', stderr="")

    monkeypatch.setattr(heads.subprocess, "run", fake_run)
    r = client.post("/api/heads/install")
    assert r.json() == {"ok": True, "report": {"launcher": "x"}}
    assert ran == [[os.path.join(ROOT, "bin", "heads"), "install"]]


# ---------------------------------------------------------------- the heads side
def _string_constants(path):
    tree = ast.parse(open(path, encoding="utf-8").read())
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(
                    getattr(body[0], "value", None), ast.Constant):
                docstrings.add(id(body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docstrings:
            yield node.lineno, node.value


def test_the_heads_package_calls_only_the_heads_api():
    pkg = os.path.join(ROOT, "heads")
    offenders = []
    for fn in sorted(os.listdir(pkg)):
        if not fn.endswith(".py"):
            continue
        for line, value in _string_constants(os.path.join(pkg, fn)):
            for m in re.finditer(r"/api/[A-Za-z_]*", value):
                if not value[m.start():].startswith("/api/heads"):
                    offenders.append(f"heads/{fn}:{line}: {value!r}")
    assert offenders == [], "the heads may call only /api/heads/…:\n" + "\n".join(offenders)
    from heads import session
    assert session.HEADS_API == "/api/heads"
    assert session.session_route("s-1", "reply") == "/api/heads/sessions/s-1/reply"


def test_nothing_imports_or_launches_the_old_package_or_installed_copy():
    try:
        files = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True,
                               timeout=30, check=True, encoding="utf-8").stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git ls-files unavailable")
    code = re.compile(r"\.(py|sh|js|html|desktop|toml|ini|cfg|service)$|(^|/)bin/[^/.]+$")
    live = re.compile(r"(-m\s+desktop_head\b|\bfrom\s+desktop_head\b|\bimport\s+desktop_head\b|"
                      r"holo-head-station/bin/|desktop_head/install|python3 -m desktop_head)")
    hits = []
    for rel in files:
        if not code.search(rel) or rel.startswith("docs/") or "/docs/" in rel \
                or rel.endswith("tests/test_heads_api.py"):
            continue                    # docs/train evidence + archived cards are history
        path = os.path.join(REPO, rel)
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if live.search(line):
                hits.append(f"{rel}:{n}: {line.strip()[:120]}")
    assert hits == [], "the old desktop_head package / installed copy is still used:\n" + \
        "\n".join(hits)
    assert not os.path.exists(os.path.join(REPO, "desktop_head")), "leave no duplicate copy"

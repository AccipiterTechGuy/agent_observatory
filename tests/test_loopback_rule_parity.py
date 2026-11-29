"""The suite's loopback request rule stays ONE rule across four services (audit 2026-11-14).

``loopback_rule.py`` is copied byte-for-byte into the observatory, ptyd, vtt and the voice sidecar
(they run on separate venvs and must not import each other — see the file's docstring). This test
fails when a copy drifts, and runs one behaviour table through every service's ADAPTER so the way
each one applies the rule stays in step too:

  * observatory (runtime/request_guard.py) and vtt (vtt/request_guard.py): Host always; Origin on
    unsafe methods and WebSockets;
  * ptyd (ptyd/request_guard.py): Host always; Origin on EVERY request (no page may read it);
  * sidecar (voice/sidecar_guard.py): Host always; Origin on unsafe methods, against its CORS list.

Every module is loaded by file path under a throwaway package name, so nothing here imports the
services' third-party dependencies or adds a ``sys.path`` entry.
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COPIES = {
    "observatory": ROOT / "agent_observatory" / "runtime" / "loopback_rule.py",
    "ptyd": ROOT / "pty_terminal" / "ptyd" / "loopback_rule.py",
    "vtt": ROOT / "video_transformation_to_text" / "vtt" / "loopback_rule.py",
    "sidecar": ROOT / "agent_observatory" / "voice" / "loopback_rule.py",
}
OWN_PORT = 8131
HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver", "test"})
SIDECAR_ORIGINS = (f"http://127.0.0.1:{OWN_PORT}", f"http://localhost:{OWN_PORT}")


def test_every_copy_is_byte_identical():
    texts = {name: path.read_bytes() for name, path in COPIES.items()}
    reference = texts["observatory"]
    drifted = [name for name, text in texts.items() if text != reference]
    assert not drifted, (f"loopback_rule.py drifted in {drifted}: copy "
                         f"{COPIES['observatory'].relative_to(ROOT)} over them")


def test_every_copy_lists_every_other_copy():
    text = COPIES["observatory"].read_text(encoding="utf-8")
    for path in COPIES.values():
        assert str(path.relative_to(ROOT)) in text


def _package(name: str, directory: Path) -> types.ModuleType:
    """An empty package whose submodules load from ``directory`` (its __init__ is NOT run)."""
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(directory)]
    pkg.__package__ = name
    return pkg


def _load(qualname: str, path: Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(qualname, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualname] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def adapters():
    saved = {k: v for k, v in sys.modules.items()
             if k.split(".")[0] in {"runtime", "loopback_rule", "_parity_ptyd", "_parity_vtt",
                                    "_parity_sidecar_guard"}}
    try:
        # observatory: runtime/request_guard.py does `from runtime import loopback_rule`
        sys.modules["runtime"] = _package("runtime", COPIES["observatory"].parent)
        obs = _load("runtime.request_guard", COPIES["observatory"].parent / "request_guard.py")
        # ptyd / vtt: `from . import loopback_rule`
        sys.modules["_parity_ptyd"] = _package("_parity_ptyd", COPIES["ptyd"].parent)
        ptyd = _load("_parity_ptyd.request_guard", COPIES["ptyd"].parent / "request_guard.py")
        sys.modules["_parity_vtt"] = _package("_parity_vtt", COPIES["vtt"].parent)
        vtt = _load("_parity_vtt.request_guard", COPIES["vtt"].parent / "request_guard.py")
        # sidecar: `import loopback_rule` (it runs with voice/ as its working directory)
        _load("loopback_rule", COPIES["sidecar"])
        side = _load("_parity_sidecar_guard", COPIES["sidecar"].parent / "sidecar_guard.py")
        yield {"observatory": obs, "ptyd": ptyd, "vtt": vtt, "sidecar": side}
    finally:
        for k in [k for k in sys.modules
                  if k.split(".")[0] in {"runtime", "loopback_rule", "_parity_ptyd",
                                         "_parity_vtt", "_parity_sidecar_guard"}]:
            del sys.modules[k]
        sys.modules.update(saved)


def _scope(kind, method, host, origin):
    headers = []
    if host is not None:
        headers.append((b"host", host.encode("latin-1")))
    if origin is not None:
        headers.append((b"origin", origin.encode("latin-1")))
    scope = {"type": kind, "headers": headers, "server": ("127.0.0.1", OWN_PORT)}
    if kind == "http":
        scope["method"] = method
    return scope


def _verdicts(adapters, kind, method, host, origin):
    scope = _scope(kind, method, host, origin)
    hdrs = {}
    if host is not None:
        hdrs["Host"] = host
    if origin is not None:
        hdrs["Origin"] = origin
    vtt_method = "POST" if kind == "websocket" else method   # vtt has no WebSockets
    return {
        "observatory": adapters["observatory"].check(scope, HOSTS, frozenset({OWN_PORT})),
        "ptyd": adapters["ptyd"].check(scope, HOSTS, frozenset({OWN_PORT})),
        "vtt": adapters["vtt"].request_refusal(vtt_method, hdrs, OWN_PORT, hosts=HOSTS,
                                               ports=frozenset()),
        "sidecar": adapters["sidecar"].check(scope, SIDECAR_ORIGINS, HOSTS),
    }


# (kind, method, Host, Origin, refused?) for an UNSAFE request or a WebSocket — every adapter
# must agree on every row.
UNSAFE_TABLE = [
    ("http", "POST", "127.0.0.1:8131", None, False),
    ("http", "POST", "localhost:8131", None, False),
    ("http", "POST", "[::1]:8131", None, False),
    ("http", "POST", "testserver", None, False),
    ("http", "POST", None, None, False),                                 # HTTP/1.0, no Host
    ("http", "POST", "127.0.0.1:8131", "http://127.0.0.1:8131", False),
    ("http", "POST", "127.0.0.1:8131", "http://localhost:8131", False),
    ("http", "DELETE", "127.0.0.1:8131", "http://127.0.0.1:8131", False),
    ("websocket", None, "127.0.0.1:8131", None, False),
    ("websocket", None, "127.0.0.1:8131", "http://127.0.0.1:8131", False),
    ("http", "POST", "evil.example:8131", None, True),                   # DNS rebinding
    ("http", "POST", "evil.example:8131", "http://evil.example:8131", True),
    ("http", "POST", "127.0.0.1.evil.example", None, True),
    ("http", "POST", "0.0.0.0:8131", None, True),
    ("http", "POST", "127.0.0.1:8131", "https://evil.example", True),    # CSRF
    ("http", "POST", "127.0.0.1:8131", "null", True),
    ("http", "POST", "127.0.0.1:8131", "", True),
    ("http", "POST", "127.0.0.1:8131", "http://127.0.0.1:8177", True),   # another loopback port
    ("http", "POST", "127.0.0.1:8131", "http://localhost:8787", True),
    ("http", "POST", "127.0.0.1:8131", "http://127.0.0.1", True),
    ("http", "POST", "127.0.0.1:8131", "http://user@127.0.0.1:8131", True),
    ("http", "POST", "127.0.0.1:8131", "http://127.0.0.1:8131/path", True),
    ("http", "POST", "127.0.0.1:8131", "ftp://127.0.0.1:8131", True),
    ("http", "PUT", "127.0.0.1:8131", "http://evil.example", True),
    ("http", "PATCH", "127.0.0.1:8131", "http://evil.example", True),
    ("websocket", None, "127.0.0.1:8131", "http://evil.example", True),
    ("websocket", None, "127.0.0.1:8131", "http://127.0.0.1:8177", True),
    ("websocket", None, "evil.example:8131", None, True),
]


@pytest.mark.parametrize("kind,method,host,origin,refused", UNSAFE_TABLE)
def test_unsafe_requests_get_one_verdict_everywhere(adapters, kind, method, host, origin, refused):
    verdicts = _verdicts(adapters, kind, method, host, origin)
    wrong = {name: v for name, v in verdicts.items() if (v is not None) != refused}
    assert not wrong, f"expected refused={refused}, got {wrong}"


@pytest.mark.parametrize("origin,ptyd_refuses", [
    (None, False), ("http://127.0.0.1:8131", False),
    ("https://evil.example", True), ("http://127.0.0.1:8177", True), ("null", True),
])
def test_safe_reads(adapters, origin, ptyd_refuses):
    # A GET is never Origin-checked by the observatory, vtt or the sidecar (CORS hides the body
    # from a foreign page); ptyd checks every request.
    verdicts = _verdicts(adapters, "http", "GET", "127.0.0.1:8131", origin)
    assert verdicts["observatory"] is None and verdicts["vtt"] is None
    assert verdicts["sidecar"] is None
    assert (verdicts["ptyd"] is not None) == ptyd_refuses


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8131", "localhost.evil.example"])
def test_foreign_host_on_a_read_is_refused_everywhere(adapters, host):
    verdicts = _verdicts(adapters, "http", "GET", host, None)
    assert all(v is not None and "foreign Host" in v for v in verdicts.values()), verdicts


def test_no_adapter_parses_origins_or_hosts_itself():
    # the parsing lives in loopback_rule.py only; an adapter that re-implements it can drift
    adapters_src = [
        ROOT / "agent_observatory" / "runtime" / "request_guard.py",
        ROOT / "pty_terminal" / "ptyd" / "request_guard.py",
        ROOT / "video_transformation_to_text" / "vtt" / "request_guard.py",
        ROOT / "agent_observatory" / "voice" / "sidecar_guard.py",
    ]
    for path in adapters_src:
        text = path.read_text(encoding="utf-8")
        assert "urlsplit" not in text and "urlparse" not in text, path
        assert "rule.refusal(" in text, path


def test_the_three_asgi_services_wrap_their_header_layer_the_same_way():
    # wrap_outermost() puts each ASGI service's response-header layer outside Starlette's own
    # ServerErrorMiddleware (item 7, audit rework 2026-11-15). Three copies for the same reason as
    # the rule file; their code (docstrings aside) must stay identical. vtt is stdlib http.server
    # and adds its headers in Handler.end_headers() instead.
    import ast

    def code(path: Path) -> str:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "wrap_outermost")
        body = fn.body[1:] if (isinstance(fn.body[0], ast.Expr)
                               and isinstance(fn.body[0].value, ast.Constant)) else fn.body
        return ast.dump(fn.args) + "".join(ast.dump(stmt) for stmt in body)

    copies = {
        "observatory": ROOT / "agent_observatory" / "runtime" / "security_headers.py",
        "ptyd": ROOT / "pty_terminal" / "ptyd" / "request_guard.py",
        "sidecar": ROOT / "agent_observatory" / "voice" / "sidecar_guard.py",
    }
    dumps = {name: code(path) for name, path in copies.items()}
    drifted = [name for name, dump in dumps.items() if dump != dumps["observatory"]]
    assert not drifted, f"wrap_outermost drifted in {drifted}"

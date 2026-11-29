"""The junk sweep (scripts/sweep_test_store_junk.py) removes ONLY test-fixture artifacts.

Card §4 shape: a fixture store with 2 junk + 2 genuine chats — the sweep must remove the
2 junk (chat .md + tool_calls .jsonl + code_history .md siblings + the registry rows and
id-registry entries pointing at them) and leave every genuine artifact byte-intact. The
fingerprint is EVIDENCE (cwd /tmp/ws, fixture pane ids K0/%4/T2/%18/shared:5.1, the
pid:4242|start:1.0 test identity), never a date range — and a chat a GENUINE registry row
maps to survives even when its frontmatter matches the fixture shape.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sweep_test_store_junk.py"


@pytest.fixture(scope="module")
def sweeper():
    spec = importlib.util.spec_from_file_location("sweep_test_store_junk", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _chat(root: Path, chat_id: str, *, pane: str, cwd: str) -> Path:
    """Write a minimal but honestly-shaped chat .md (frontmatter + one section)."""
    p = root / "chat_history" / f"{chat_id}.md"
    p.write_text(
        "---\n"
        f"chat_id: {chat_id}\n"
        "created_at: 2026-07-24T12:00:00+03:00\n"
        f"pane_id: {json.dumps(pane)}\n"
        f"addr: {json.dumps(pane)}\n"
        "runtime: \"claude\"\n"
        "command: \"claude\"\n"
        f"cwd: {json.dumps(cwd)}\n"
        "---\n\n"
        f"# Chat {chat_id}\n\n## 2026-07-24 12:00:00 Europe/Athens - user\n\nhello\n",
        encoding="utf-8")
    return p


def _store(tmp_path: Path) -> Path:
    """2 junk + 2 genuine chats, each with the full sibling/registry shape."""
    root = tmp_path / "pane_logs"
    for sub in ("chat_history", "tool_calls", "code_history"):
        (root / sub).mkdir(parents=True)

    # GENUINE: a real pane identity + real cwd, full sibling set, genuine registry row.
    _chat(root, "chat_20260724_120000_genu0001", pane="a1b2c3d4e5f6",
          cwd="/home/user/realproject")
    (root / "tool_calls" / "chat_20260724_120000_genu0001.jsonl").write_text(
        '{"ts": 1, "tool": "Write", "target": "app.py"}\n', encoding="utf-8")
    (root / "code_history" / "chat_20260724_120000_genu0001.md").write_text(
        "# code\n", encoding="utf-8")
    # GENUINE: same day as the junk (a date-range sweep would kill it — it must survive).
    _chat(root, "chat_20260724_120001_genu0002", pane="f6e5d4c3b2a1",
          cwd="/home/user/other")

    # JUNK 1: the /tmp/ws workspace + the fixture process identity, with siblings.
    _chat(root, "chat_20260724_120002_junk0001", pane="K0", cwd="/tmp/ws")
    (root / "tool_calls" / "chat_20260724_120002_junk0001.jsonl").write_text(
        '{"ts": 1, "tool": "Bash"}\n', encoding="utf-8")
    (root / "code_history" / "chat_20260724_120002_junk0001.md").write_text(
        "# junk code\n", encoding="utf-8")
    # JUNK 2: a fixture pane id, no registry mapping at all (the orphan shape).
    _chat(root, "chat_20260724_120003_junk0002", pane="%4", cwd="")

    (root / "chat_history" / "pane_registry.json").write_text(json.dumps({"panes": {
        "a1b2c3d4e5f6|pid:911|start:111.0": {
            "chat_id": "chat_20260724_120000_genu0001", "pane_id": "a1b2c3d4e5f6",
            "identity": "a1b2c3d4e5f6|pid:911|start:111.0", "runtime": "claude",
            "first_seen": "2026-07-24T12:00:00+03:00", "last_used": "2026-07-24T12:00:00+03:00"},
        "f6e5d4c3b2a1|pid:922|start:222.0": {
            "chat_id": "chat_20260724_120001_genu0002", "pane_id": "f6e5d4c3b2a1",
            "identity": "f6e5d4c3b2a1|pid:922|start:222.0", "runtime": "kimi",
            "first_seen": "2026-07-24T12:00:01+03:00", "last_used": "2026-07-24T12:00:01+03:00"},
        "K0|pid:4242|start:1.0": {
            "chat_id": "chat_20260724_120002_junk0001", "pane_id": "K0",
            "identity": "K0|pid:4242|start:1.0", "runtime": "kimi",
            "first_seen": "2026-07-24T12:00:02+03:00", "last_used": "2026-07-24T12:00:02+03:00"},
    }}), encoding="utf-8")
    (root / "chat_history" / "id_registry.json").write_text(json.dumps({"ids": {
        cid: {"reserved_at": "2026-07-24T12:00:00+03:00"}
        for cid in ("chat_20260724_120000_genu0001", "chat_20260724_120001_genu0002",
                    "chat_20260724_120002_junk0001", "chat_20260724_120003_junk0002")}}),
        encoding="utf-8")

    # The recorder hermes parsed-cache: one fixture file (H2 + pid 4242), one genuine.
    (root / "hermes").mkdir()
    (root / "hermes" / "H2.4242_1783842189.all.json").write_text(
        '{"lines": ["❯ user", "typed directly into the pane"]}\n', encoding="utf-8")
    (root / "hermes" / "a1b2c3d4e5f6.1234567_1783842189.conv.json").write_text(
        '{"lines": ["❯ user", "genuine"]}\n', encoding="utf-8")
    return root


def test_dry_run_lists_everything_and_removes_nothing(sweeper, tmp_path, capsys):
    root = _store(tmp_path)
    assert sweeper.sweep(root, apply=False) == 0
    out = capsys.readouterr().out
    assert "chat_20260724_120002_junk0001" in out and "chat_20260724_120003_junk0002" in out
    assert "K0|pid:4242|start:1.0" in out
    assert "H2.4242_1783842189.all.json" in out
    assert "DRY-RUN" in out
    # nothing touched: all four chats + both registries + siblings still on disk
    assert len(list((root / "chat_history").glob("chat_*.md"))) == 4
    assert (root / "tool_calls" / "chat_20260724_120002_junk0001.jsonl").exists()
    assert (root / "hermes" / "H2.4242_1783842189.all.json").exists()
    assert len(json.loads((root / "chat_history" / "pane_registry.json")
                          .read_text(encoding="utf-8"))["panes"]) == 3


def test_apply_removes_only_the_junk(sweeper, tmp_path):
    root = _store(tmp_path)
    assert sweeper.sweep(root, apply=True) == 0

    chats = {p.name for p in (root / "chat_history").glob("chat_*.md")}
    assert chats == {"chat_20260724_120000_genu0001.md", "chat_20260724_120001_genu0002.md"}
    # junk siblings gone, genuine siblings intact
    assert not (root / "tool_calls" / "chat_20260724_120002_junk0001.jsonl").exists()
    assert not (root / "code_history" / "chat_20260724_120002_junk0001.md").exists()
    assert (root / "tool_calls" / "chat_20260724_120000_genu0001.jsonl").exists()
    assert (root / "code_history" / "chat_20260724_120000_genu0001.md").exists()
    # registry: both genuine rows intact, the fixture-identity row dropped
    panes = json.loads((root / "chat_history" / "pane_registry.json").read_text(encoding="utf-8"))["panes"]
    assert set(panes) == {"a1b2c3d4e5f6|pid:911|start:111.0",
                          "f6e5d4c3b2a1|pid:922|start:222.0"}
    # id registry: junk ids dropped, genuine ids kept
    ids = json.loads((root / "chat_history" / "id_registry.json").read_text(encoding="utf-8"))["ids"]
    assert set(ids) == {"chat_20260724_120000_genu0001", "chat_20260724_120001_genu0002"}
    # hermes cache: the fixture file gone, the genuine one kept
    assert not (root / "hermes" / "H2.4242_1783842189.all.json").exists()
    assert (root / "hermes" / "a1b2c3d4e5f6.1234567_1783842189.conv.json").exists()


def test_a_genuine_registry_mapping_saves_a_fingerprinted_chat(sweeper, tmp_path):
    """The card's safety clause: frontmatter alone never convicts — a chat a GENUINE
    pane_registry row maps to survives even with fixture-shaped frontmatter."""
    root = tmp_path / "pane_logs"
    (root / "chat_history").mkdir(parents=True)
    _chat(root, "chat_20260724_120010_keep0001", pane="K0", cwd="/tmp/ws")
    (root / "chat_history" / "pane_registry.json").write_text(json.dumps({"panes": {
        "a1b2c3d4e5f6|pid:911|start:111.0": {      # a GENUINE row claims this chat
            "chat_id": "chat_20260724_120010_keep0001", "pane_id": "a1b2c3d4e5f6",
            "identity": "a1b2c3d4e5f6|pid:911|start:111.0", "runtime": "kimi",
            "first_seen": "2026-07-24T12:00:10+03:00", "last_used": "2026-07-24T12:00:10+03:00"},
    }}), encoding="utf-8")

    assert sweeper.sweep(root, apply=True) == 0
    assert (root / "chat_history" / "chat_20260724_120010_keep0001.md").exists()
    panes = json.loads((root / "chat_history" / "pane_registry.json").read_text(encoding="utf-8"))["panes"]
    assert set(panes) == {"a1b2c3d4e5f6|pid:911|start:111.0"}


def test_tmp_ws_sibling_cwds_survive_but_true_descendants_are_junk(sweeper, tmp_path):
    """The workspace fingerprint has a PATH BOUNDARY (audit rework #1): the test workspace
    is exactly /tmp/ws or something inside it — lexical siblings like /tmp/ws-real-project
    are genuine operator dirs and their chats must survive even with NO registry mapping."""
    root = tmp_path / "pane_logs"
    (root / "chat_history").mkdir(parents=True)
    # unmapped, real 12-hex panes, same day — only the cwd differs
    _chat(root, "chat_20260724_120020_keep0002", pane="abcdef123456", cwd="/tmp/ws-real-project")
    _chat(root, "chat_20260724_120021_keep0003", pane="123456abcdef", cwd="/tmp/ws2")
    _chat(root, "chat_20260724_120022_junk0004", pane="aabbccddee00", cwd="/tmp/ws")
    _chat(root, "chat_20260724_120023_junk0005", pane="00eeddccbbaa", cwd="/tmp/ws/sub/dir")

    assert sweeper.sweep(root, apply=True) == 0
    remaining = {p.name for p in (root / "chat_history").glob("chat_*.md")}
    assert remaining == {"chat_20260724_120020_keep0002.md", "chat_20260724_120021_keep0003.md"}


def test_main_defaults_to_dry_run_and_honours_root(sweeper, tmp_path, capsys):
    root = _store(tmp_path)
    assert sweeper.main(["--root", str(root)]) == 0
    assert len(list((root / "chat_history").glob("chat_*.md"))) == 4     # dry-run
    assert sweeper.main(["--root", str(root), "--apply"]) == 0
    assert len(list((root / "chat_history").glob("chat_*.md"))) == 2

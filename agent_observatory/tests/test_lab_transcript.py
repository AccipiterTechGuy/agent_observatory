"""LLM Lab — human-readable ``<id>.md`` transcript derived from ``<id>.jsonl``.

The JSONL is the source of truth (UI + stats read it). Alongside it,
``runs.py`` maintains a clean ``.md`` that reads like a plain conversation:
role label + content only, no ``ts`` / ``sampling`` / ``usage`` / ``event``
keys. This test guards the format, the in-sync property, the delete
semantics, and a few defensive edges (legacy rows, side-car thinking, etc.).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


_OBSERVATORY = Path(__file__).resolve().parent.parent
if str(_OBSERVATORY) not in sys.path:
    sys.path.insert(0, str(_OBSERVATORY))

from llm_lab.runs import (  # noqa: E402
    append_event, delete_session, list_sessions, read_session, write_transcript,
)


# ---------- helpers ----------

def _user(content: str, **sampling) -> dict:
    return {
        "event": "user_message",
        "role": "user",
        "content": content,
        "sampling": {"temperature": 0.7, "top_p": 0.95,
                     "max_tokens": 4096, "enable_thinking": False,
                     **sampling},
    }


def _assistant(content: str, **usage) -> dict:
    base = {"prompt_tokens": 7, "completion_tokens": 4}
    base.update(usage)
    return {
        "event": "assistant_message",
        "role": "assistant",
        "content": content,
        "usage": base,
    }


# ---------- the spec example ----------

def test_two_turn_chat_produces_clean_md_exact_match(tmp_path):
    """The exact shape from the brief: 2 user + 2 assistant turns, blank line
    between turns, NO metadata keys leak into the transcript."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_two_turn"
    append_event(runs_dir, sid, _user("hi"))
    append_event(runs_dir, sid, _assistant("Hello! How can I help you today?"))
    append_event(runs_dir, sid, _user("100 word story"))
    append_event(runs_dir, sid, _assistant(
        "The old clockmaker's shop smelled of dust and time. ..."
    ))

    md = runs_dir / f"{sid}.md"
    assert md.exists(), "transcript .md was not written"
    text = md.read_text(encoding="utf-8")

    # No metadata keys leak through.
    for forbidden in ("sampling", "usage", "event", "ts", "prompt_tokens",
                      "completion_tokens", "enable_thinking", "top_p"):
        assert forbidden not in text, f"{forbidden!r} leaked into transcript"

    # Exact format from the brief.
    expected = (
        "**user:** hi\n"
        "\n"
        "**assistant:** Hello! How can I help you today?\n"
        "\n"
        "**user:** 100 word story\n"
        "\n"
        "**assistant:** The old clockmaker's shop smelled of dust and time. ...\n"
    )
    assert text == expected


# ---------- incremental sync ----------

def test_md_stays_in_sync_as_each_event_arrives(tmp_path):
    """After every append_event, the .md reflects the latest state — no
    missed updates, no overwrites of prior turns."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_incremental"

    append_event(runs_dir, sid, _user("first"))
    assert (runs_dir / f"{sid}.md").read_text(encoding="utf-8") == "**user:** first\n"

    append_event(runs_dir, sid, _assistant("reply"))
    assert (runs_dir / f"{sid}.md").read_text(encoding="utf-8") == (
        "**user:** first\n\n**assistant:** reply\n"
    )

    append_event(runs_dir, sid, _user("second"))
    assert (runs_dir / f"{sid}.md").read_text(encoding="utf-8") == (
        "**user:** first\n\n**assistant:** reply\n\n**user:** second\n"
    )

    append_event(runs_dir, sid, _assistant("again"))
    assert (runs_dir / f"{sid}.md").read_text(encoding="utf-8") == (
        "**user:** first\n\n**assistant:** reply\n\n"
        "**user:** second\n\n**assistant:** again\n"
    )


def test_md_regenerates_from_existing_jsonl(tmp_path):
    """If the .md is missing (e.g. brand-new install, drift, manual edit),
    write_transcript heals it from the JSONL."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_heal"
    append_event(runs_dir, sid, _user("hi"))
    append_event(runs_dir, sid, _assistant("hello"))
    # Simulate the .md being lost.
    (runs_dir / f"{sid}.md").unlink()
    assert not (runs_dir / f"{sid}.md").exists()

    out = write_transcript(runs_dir, sid)
    assert out is not None
    assert (runs_dir / f"{sid}.md").read_text(encoding="utf-8") == (
        "**user:** hi\n\n**assistant:** hello\n"
    )


# ---------- delete ----------

def test_delete_session_removes_jsonl_md_and_meta(tmp_path):
    """delete_session must clean up .jsonl, .md, AND the .meta.jsonl sidecar."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_delete"
    append_event(runs_dir, sid, _user("x"))
    append_event(runs_dir, sid, _assistant("y"))
    assert (runs_dir / f"{sid}.jsonl").exists()
    assert (runs_dir / f"{sid}.md").exists()
    assert (runs_dir / f"{sid}.meta.jsonl").exists(), ".meta.jsonl must be created"

    assert delete_session(runs_dir, sid) is True
    assert not (runs_dir / f"{sid}.jsonl").exists()
    assert not (runs_dir / f"{sid}.md").exists()
    assert not (runs_dir / f"{sid}.meta.jsonl").exists()


def test_delete_session_works_when_md_absent(tmp_path):
    """delete_session must not fail if only the .jsonl exists."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_delete_no_md"
    append_event(runs_dir, sid, _user("x"))
    (runs_dir / f"{sid}.md").unlink()
    assert delete_session(runs_dir, sid) is True
    assert not (runs_dir / f"{sid}.jsonl").exists()


def test_delete_session_returns_false_when_jsonl_missing(tmp_path):
    """Contract: returns False when there is no .jsonl — even if an orphan
    .md is sitting around."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_orphan_md"
    runs_dir.mkdir()
    (runs_dir / f"{sid}.md").write_text("**user:** orphan\n", encoding="utf-8")
    assert delete_session(runs_dir, sid) is False
    # The orphan .md is left alone — the session was never created.
    assert (runs_dir / f"{sid}.md").exists()


# ---------- filtering ----------

def test_non_message_events_excluded_from_md(tmp_path):
    """Anything that isn't user_message or assistant_message is dropped —
    no metadata or bookkeeping rows leak into the transcript."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_filter"
    append_event(runs_dir, sid, {
        "event": "session_start", "role": "system",
        "content": "should be filtered out",
        "ts": 1.0,
    })
    append_event(runs_dir, sid, _user("hi"))
    text = (runs_dir / f"{sid}.md").read_text(encoding="utf-8")
    assert "session_start" not in text
    assert "should be filtered out" not in text
    assert text == "**user:** hi\n"


def test_thinking_sidecar_does_not_create_md(tmp_path):
    """Only <id>.jsonl drives the .md — a bare .thinking.jsonl sidecar
    (the pre-streamed reasoning trace) must NOT spawn a transcript."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_thinking_only"
    runs_dir.mkdir()
    (runs_dir / f"{sid}.thinking.jsonl").write_text(
        json.dumps({"ts": 1.0, "round": 1, "content": "thoughts"}) + "\n",
        encoding="utf-8",
    )
    assert write_transcript(runs_dir, sid) is None
    assert not (runs_dir / f"{sid}.md").exists()


# ---------- list / sidebar ----------

def test_list_sessions_unchanged(tmp_path):
    """list_sessions still drives the sidebar from *.jsonl; the .md is
    a derived sidecar and must not appear as its own session."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_list"
    append_event(runs_dir, sid, _user("x"))
    sessions = list_sessions(runs_dir)
    assert [s["id"] for s in sessions] == [sid]


# ---------- empty / edges ----------

def test_empty_session_produces_no_md(tmp_path):
    runs_dir = tmp_path / "runs"
    sid = "transcript_empty"
    assert write_transcript(runs_dir, sid) is None
    assert not (runs_dir / f"{sid}.md").exists()


def test_jsonl_with_no_displayable_events_produces_no_md(tmp_path):
    runs_dir = tmp_path / "runs"
    sid = "transcript_only_metadata"
    append_event(runs_dir, sid, {
        "event": "session_start", "role": "system", "content": "",
        "ts": 1.0,
    })
    # The .md.tmp should be cleaned up (atomic write).
    assert not (runs_dir / f"{sid}.md").exists()
    assert not (runs_dir / f"{sid}.md.tmp").exists()


def test_unicode_content_preserved(tmp_path):
    runs_dir = tmp_path / "runs"
    sid = "transcript_unicode"
    append_event(runs_dir, sid, _user("こんにちは 🌊"))
    append_event(runs_dir, sid, _assistant("Здравствуйте 🎉"))
    text = (runs_dir / f"{sid}.md").read_text(encoding="utf-8")
    assert "こんにちは 🌊" in text
    assert "Здравствуйте 🎉" in text
    assert text == "**user:** こんにちは 🌊\n\n**assistant:** Здравствуйте 🎉\n"


def test_multimodal_content_joined_to_text(tmp_path):
    """Defensive: a future multimodal user message with a list of
    ``{type:text, text:...}`` parts should render joined text, not a repr."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_multimodal"
    append_event(runs_dir, sid, {
        "event": "user_message",
        "role": "user",
        "content": [
            {"type": "text", "text": "look at this "},
            {"type": "image_url", "image_url": "http://x/y.png"},
            {"type": "text", "text": "and tell me"},
        ],
        "sampling": {},
    })
    text = (runs_dir / f"{sid}.md").read_text(encoding="utf-8")
    assert text == "**user:** look at this \nand tell me\n"


def test_role_default_when_role_key_missing(tmp_path):
    """Defensive: if a row forgets the role key, fall back to the event name."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_no_role"
    runs_dir.mkdir()
    (runs_dir / f"{sid}.jsonl").write_text(
        json.dumps({"event": "user_message", "content": "no role key"}) + "\n"
        + json.dumps({"event": "assistant_message", "content": "ok"}) + "\n",
        encoding="utf-8",
    )
    out = write_transcript(runs_dir, sid)
    assert out is not None
    text = out.read_text(encoding="utf-8")
    assert text == "**user:** no role key\n\n**assistant:** ok\n"


def test_append_event_keeps_working_when_transcript_write_fails(tmp_path, monkeypatch):
    """append_event must NOT propagate a transcript-write error — the .jsonl
    is authoritative, the .md is best-effort derived."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_append_resilient"

    def _boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr("llm_lab.runs.write_transcript", _boom)
    # Must not raise — .jsonl is still appended.
    append_event(runs_dir, sid, _user("survives"))
    rows = [json.loads(l) for l in
            (runs_dir / f"{sid}.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["content"] == "survives"


# ---------- read_session + slim format ----------

def test_read_session_returns_slim_records_metadata_in_sidecar(tmp_path):
    """read_session returns the slim main JSONL records: role + content + ts.
    The event key and metadata (sampling/usage) are absent from the main JSONL
    — they live in the .meta.jsonl sidecar.  The .md transcript is unaffected."""
    runs_dir = tmp_path / "runs"
    sid = "transcript_read"
    append_event(runs_dir, sid, _user("q", temperature=0.3))
    append_event(runs_dir, sid, _assistant("a", completion_tokens=2))

    # Main JSONL is slim.
    rows = read_session(runs_dir, sid)
    assert len(rows) == 2
    assert rows[0]["role"] == "user"
    assert rows[0]["content"] == "q"
    assert "event" not in rows[0],    "event key must be absent from slim JSONL"
    assert "sampling" not in rows[0], "sampling must be in .meta.jsonl"
    assert rows[1]["role"] == "assistant"
    assert rows[1]["content"] == "a"
    assert "event" not in rows[1],  "event key must be absent from slim JSONL"
    assert "usage" not in rows[1], "usage must be in .meta.jsonl"

    # Metadata sidecar carries sampling + usage.
    meta_path = runs_dir / f"{sid}.meta.jsonl"
    assert meta_path.exists(), ".meta.jsonl sidecar must exist"
    meta_rows = [json.loads(l) for l in meta_path.read_text(encoding="utf-8").splitlines()]
    assert len(meta_rows) == 2
    assert meta_rows[0]["role"] == "user"
    assert meta_rows[0]["sampling"]["temperature"] == 0.3
    assert meta_rows[1]["role"] == "assistant"
    assert meta_rows[1]["usage"]["completion_tokens"] == 2
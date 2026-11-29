"""The screenshot unit (``attachment_store``) on its own: retention, usage, clear-sent, one image
turn — all without a server, a pane or ptyd — plus the two Settings routes.

The send route's end-to-end behaviour (REAL ptyd ledger, ``observatory_sendbox``, ``mixed=False``)
stays in ``test_image_turns.py``; this file is what the extraction made testable by itself.
"""
from __future__ import annotations

import io
import os
import time
from pathlib import Path

import pytest
from PIL import Image

import attachment_store
from attachment_store import adapters, store, turns

PANE = "9f00aa11bb22"
OTHER = "7e11bb22cc33"
DAY = 24 * 3600


def png(w=40, h=30, colour=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _own_settings_file(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "ops.yaml"))
    monkeypatch.setattr(store, "_last_sweep", 0.0)


@pytest.fixture(autouse=True)
def _on_linux(monkeypatch):
    real = adapters.os_reason
    monkeypatch.setattr(adapters, "os_reason", lambda os_name=None: real(os_name or "linux"))


def sent_image(pane=PANE, colour=(200, 30, 30)) -> dict:
    att = store.save(pane, "1", png(colour=colour))
    store.claim(pane, [att["id"]])
    store.mark_sent([att["id"]], input_seq=1)
    return att


def choose(days: int) -> None:
    from operator_settings import store as ops
    ops.save({"attachments": {"sent_retention_days": days}})


# ------------------------------------------------------------------ the ceiling

def test_one_ceiling_of_20_for_every_agent_and_no_per_agent_count():
    assert store.MAX_PER_TURN == 20 and store.MAX_STAGED_PER_PANE == 40
    clis = adapters.table()["clis"]
    evidence = Path(__file__).resolve().parent.parent / adapters.table()["evidence_dir"]
    if not evidence.is_dir():
        pytest.skip("the image-turn probe evidence is an internal record that the public tree does not ship")
    for cli, row in clis.items():
        if not row.get("enabled"):
            continue
        # every enabled CLI was tested with images; a count gates a CLI ONLY if it failed 20
        assert row["tested_images"] in (20, row.get("max_images")), cli
        if cli == "hermes":
            assert "OPERATOR RULING" in row["evidence_20_skipped"]      # the 20-image test was skipped
        else:
            assert (evidence / row["evidence_20"]).is_file(), cli
        if row["tested_images"] == 20:
            assert "max_images" not in row, cli
        else:
            assert 1 <= row["max_images"] < 20 and row["evidence_limit"], cli
            for f in row["evidence_limit"]:
                assert (evidence / f).is_file(), f
    sup = adapters.support({"agent_kind": "qwen", "session": "qwen"})
    assert sup["enabled"] and sup["max_images"] is None
    paths = [f"/s/{i}.png" for i in range(20)]
    assert adapters.check(sup, paths, "x") == ""
    claude4 = adapters.support({"agent_kind": "claude", "session": "claude"})
    assert claude4["max_images"] == 4, "claude's reply stops binding past 4 images: its own gate"
    paths = [f"/s/{i}.png" for i in range(20)]
    codex = adapters.support({"agent_kind": "codex", "session": "codex"})
    assert codex["max_images"] == 6, "codex failed the 20-image test: its own recorded limit"
    assert "at most 6 images" in adapters.check(codex, paths[:7], "x") or \
        "reads at most 6 images" in adapters.check(codex, paths[:7], "x")


def test_twenty_images_claim_in_one_turn_and_a_21st_is_refused():
    ids = [store.save(PANE, "1", png())["id"] for _ in range(21)]
    with pytest.raises(store.AttachmentError, match="at most 20 images"):
        store.claim(PANE, ids)
    assert all(store.get(i)["state"] == "staged" for i in ids), "a refused claim changes nothing"
    assert len(store.claim(PANE, ids[:20])) == 20


def test_a_cli_with_a_recorded_failure_keeps_its_own_limit(monkeypatch):
    t = adapters.table()
    row = dict(t["clis"]["claude"], max_images=7)
    monkeypatch.setattr(adapters, "table", lambda: dict(t, clis=dict(t["clis"], claude=row)))
    sup = adapters.support({"agent_kind": "claude", "session": "claude"})
    assert sup["max_images"] == 7
    assert "at most 7 images" in adapters.check(sup, [f"/s/{i}.png" for i in range(8)], "x")
    assert adapters.check(sup, [f"/s/{i}.png" for i in range(7)], "x") == ""
    other = adapters.support({"agent_kind": "qwen", "session": "qwen"})
    assert other["max_images"] is None


def test_the_per_pane_draft_ceiling_is_40():
    for _ in range(40):
        store.save(PANE, "1", png())
    with pytest.raises(store.AttachmentError, match="too many unsent") as e:
        store.save(PANE, "1", png())
    assert e.value.status == 429
    store.save(OTHER, "1", png())          # another pane's draft is its own


# ------------------------------------------------------------------ retention: 7 | 30 | 90

def test_default_retention_is_30_days_and_floor_value_is_7():
    assert attachment_store.retention_days() == 30
    from operator_settings import store as ops
    assert ops.ATTACHMENT_RETENTION_DAYS == (7, 30, 90)


@pytest.mark.parametrize("days", [7, 30, 90])
def test_the_sweep_keeps_sent_images_exactly_as_long_as_chosen(days):
    choose(days)
    assert attachment_store.retention_days() == days
    att = sent_image()
    now = time.time()
    assert store.sweep(now=now + days * DAY - 3600) == {"staged": 0, "sent": 0}
    assert store.get(att["id"]) is not None
    assert store.sweep(now=now + days * DAY + 3600) == {"staged": 0, "sent": 1}
    assert store.get(att["id"]) is None


def test_a_change_applies_to_the_next_sweep_without_a_restart():
    att = sent_image()
    at = time.time() + 20 * DAY
    assert store.sweep(now=at) == {"staged": 0, "sent": 0}       # default 30 d keeps it
    choose(7)
    assert store.sweep(now=at) == {"staged": 0, "sent": 1}       # same process, same moment
    assert store.get(att["id"]) is None
    choose(90)
    again = sent_image()
    assert store.sweep(now=time.time() + 60 * DAY) == {"staged": 0, "sent": 0}
    assert store.get(again["id"]) is not None


def test_drafts_stay_fixed_at_24_hours_whatever_is_chosen():
    choose(90)
    draft = store.save(PANE, "1", png())
    now = time.time()
    assert store.sweep(now=now + 23 * 3600) == {"staged": 0, "sent": 0}
    assert store.sweep(now=now + 25 * 3600) == {"staged": 1, "sent": 0}
    assert store.get(draft["id"]) is None


def test_only_7_30_90_can_be_saved_and_the_choice_lands_in_the_yaml(tmp_path):
    import yaml
    from operator_settings import store as ops
    for bad in (0, 1, 14, 31, 365, "30", True, None, 7.0):
        with pytest.raises(ValueError):
            ops.save({"attachments": {"sent_retention_days": bad}})
    ops.save({"attachments": {"sent_retention_days": 90}})
    on_disk = yaml.safe_load((tmp_path / "ops.yaml").read_text(encoding="utf-8"))
    assert on_disk["attachments"]["sent_retention_days"] == 90
    assert ops.snapshot()["settings"]["attachments"] == {"sent_retention_days": 90}


def test_a_hand_edited_or_unreadable_value_falls_back_to_30(tmp_path):
    path = tmp_path / "ops.yaml"
    path.write_text("attachments:\n  sent_retention_days: 3\n", encoding="utf-8")
    assert attachment_store.retention_days() == 30
    path.write_text("attachments: [not, a, mapping\n", encoding="utf-8")    # corrupt yaml
    assert attachment_store.retention_days() == 30


# ------------------------------------------------------------------ usage

def test_summary_of_an_empty_store(tmp_path):
    s = attachment_store.summary()
    assert s["images"] == 0 and s["bytes"] == 0 and s["terminals"] == 0
    assert s["sent"] == 0 and s["unsent"] == 0
    assert s["path"] == str(Path(os.environ["OBSERVATORY_ATTACHMENTS_DIR"]))
    assert s["path_from_env"] is True and s["retention_days"] == 30


def test_summary_counts_images_bytes_terminals_and_sent_vs_unsent():
    sent_image()
    sent_image(OTHER)
    store.save(PANE, "1", png())                                   # staged draft
    claimed = store.save(PANE, "1", png())
    store.claim(PANE, [claimed["id"]])                             # sending
    s = attachment_store.summary()
    assert (s["images"], s["sent"], s["unsent"], s["terminals"]) == (4, 2, 2, 2)
    on_disk = sum(p.stat().st_size for p in Path(s["path"]).rglob("*") if p.is_file())
    assert s["bytes"] == on_disk, "images + thumbnails + manifests, all of it"
    assert 0 < s["sent_bytes"] < s["bytes"]


# ------------------------------------------------------------------ clear sent

def test_clear_sent_deletes_only_sent_images_with_their_thumbnails_and_manifests():
    gone = [sent_image(), sent_image(OTHER)]
    staged = store.save(PANE, "1", png())
    sending = store.save(PANE, "1", png())
    store.claim(PANE, [sending["id"]])
    root = store.root()
    outside = root.parent / "keep-me.txt"
    outside.write_text("not ours", encoding="utf-8")
    before = attachment_store.summary()

    out = attachment_store.clear_sent()

    assert out["deleted"] == 2 and out["bytes"] == before["sent_bytes"] > 0
    for att in gone:
        assert store.get(att["id"]) is None
        assert not list(root.rglob(f"{att['id']}*")), "image, thumbnail and manifest all gone"
    assert store.get(staged["id"])["state"] == "staged"
    assert store.get(sending["id"])["state"] == "sending"
    for att in (staged, sending):
        assert len(list(root.rglob(f"{att['id']}*"))) == 3
    assert outside.read_text(encoding="utf-8") == "not ours"
    after = attachment_store.summary()
    assert (after["images"], after["sent"], after["unsent"]) == (2, 0, 2)
    assert not (root / OTHER).exists(), "an emptied terminal folder is pruned"
    assert attachment_store.clear_sent() == {"deleted": 0, "bytes": 0, "failed": 0}


def test_clear_sent_never_follows_a_link_out_of_the_store(tmp_path):
    import json
    root = store.root()
    store.save(PANE, "1", png())                       # makes the root
    victim = tmp_path / "victim" / "1"
    victim.mkdir(parents=True)
    att_id = "ab" * 12
    manifest = victim / f"{att_id}.json"
    manifest.write_text(json.dumps({"id": att_id, "state": "sent", "pane_id": "x"}), "utf-8")
    precious = victim / f"{att_id}.png"
    precious.write_text("x", encoding="utf-8")
    (root / "linked-pane").symlink_to(victim.parent, target_is_directory=True)
    assert list(root.glob("*/*/*.json")), "the planted manifest IS reachable through the link"
    attachment_store.clear_sent()
    assert manifest.exists() and precious.exists()


def test_clear_sent_on_a_store_that_does_not_exist_yet(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_ATTACHMENTS_DIR", str(tmp_path / "never-made"))
    assert attachment_store.clear_sent() == {"deleted": 0, "bytes": 0, "failed": 0}
    assert attachment_store.summary()["images"] == 0


# ------------------------------------------------------------------ one image turn, no server

CLAUDE = {"agent_kind": "claude", "session": "claude"}


def test_prepare_and_settle_a_turn_that_was_written():
    a, b = store.save(PANE, "1", png()), store.save(PANE, "1", png())
    sup = attachment_store.support(CLAUDE)
    turn, refusal = attachment_store.prepare_turn(PANE, [a["id"], b["id"]], " look ", sup)
    assert refusal is None and turn["cli"] == "claude" and turn["caption"] == "look"
    assert turn["line"].endswith(" look") and turn["line"].count(".png") == 2
    assert store.get(a["id"])["state"] == "sending"
    result = {"sent": True, "submitted": True, "input_events": [{"seq": 41}]}
    attachment_store.settle_turn(turn, result)
    assert [store.get(i)["state"] for i in (a["id"], b["id"])] == ["sent", "sent"]
    assert store.get(a["id"])["input_seq"] == 41
    assert result["image_turn"]["images"] == 2 and result["image_turn"]["caption"] == "look"
    attachment_store.settle_turn(turn, {})            # idempotent: it can never un-send
    assert store.get(a["id"])["state"] == "sent"


def test_an_unwritten_turn_goes_back_to_the_draft():
    a = store.save(PANE, "1", png())
    turn, _ = attachment_store.prepare_turn(PANE, [a["id"]], "x", attachment_store.support(CLAUDE))
    attachment_store.settle_turn(turn, {})
    assert store.get(a["id"])["state"] == "staged"
    turn, _ = attachment_store.prepare_turn(PANE, [a["id"]], "x", attachment_store.support(CLAUDE))
    attachment_store.settle_turn(turn, {"delivered": True})        # a crash mid-write: not retyped
    assert store.get(a["id"])["state"] == "sent"


def test_refusals_carry_a_status_and_leave_the_images_alone():
    a = store.save(PANE, "1", png())
    sup = attachment_store.support(CLAUDE)
    _, r = attachment_store.prepare_turn(PANE, "nope", "x", sup)
    assert r["status"] == 400
    kimi = attachment_store.support({"agent_kind": "kimi", "session": "kimi"})
    _, r = attachment_store.prepare_turn(PANE, [a["id"]], "x", kimi)
    assert r["status"] == 409 and r["image_unsupported"] and "kimi" in r["error"]
    gone = {"enabled": False, "reason": "pane gone", "pane_missing": True}
    _, r = attachment_store.prepare_turn(PANE, [a["id"]], "x", gone)
    assert r["status"] == 404
    _, r = attachment_store.prepare_turn(OTHER, [a["id"]], "x", sup)       # another pane's image
    assert r["status"] == 409
    hermes = attachment_store.support({"agent_kind": "hermes", "session": "hermes"})
    _, r = attachment_store.prepare_turn(PANE, [a["id"]], "", hermes)       # caption required
    assert r["status"] == 409 and "few words" in r["error"]
    assert store.get(a["id"])["state"] == "staged", "every refusal released the claim"


def test_a_double_claim_types_the_images_once():
    a = store.save(PANE, "1", png())
    sup = attachment_store.support(CLAUDE)
    first, _ = attachment_store.prepare_turn(PANE, [a["id"]], "x", sup)
    second, refusal = attachment_store.prepare_turn(PANE, [a["id"]], "x", sup)
    assert first and second is None and refusal["status"] == 409


# ------------------------------------------------------------------ the Settings routes

@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.attachments import attachments_router
    from runtime.request_guard import LoopbackGuard
    app = FastAPI()
    app.add_middleware(LoopbackGuard)
    app.include_router(attachments_router)
    return TestClient(app, base_url="http://127.0.0.1:8131")


def test_summary_route_is_read_only_and_host_guarded(client):
    sent_image()
    r = client.get("/api/attachments/summary")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["ok"] and body["images"] == 1 and body["sent"] == 1
    assert client.post("/api/attachments/summary").status_code == 405
    assert client.get("/api/attachments/summary", headers={"host": "evil.example"}
                      ).status_code in (400, 403)


def test_clear_sent_route_deletes_sent_only_and_refuses_a_foreign_origin(client):
    sent_image()
    keep = store.save(PANE, "1", png())
    assert client.post("/api/attachments/clear_sent",
                       headers={"origin": "http://evil.example"}).status_code == 403
    assert attachment_store.summary()["sent"] == 1, "a cross-site POST deleted nothing"
    r = client.post("/api/attachments/clear_sent", headers={"origin": "http://127.0.0.1:8131"})
    assert r.status_code == 200 and r.json()["deleted"] == 1 and r.json()["bytes"] > 0
    assert store.get(keep["id"])["state"] == "staged"
    assert client.get("/api/attachments/summary").json()["images"] == 1


# ------------------------------------------------------------------ audit rework #1: store defects

def test_pruning_never_follows_a_link_out_of_the_store(tmp_path):
    root = store.root()
    store.save(PANE, "1", png())
    outside = tmp_path / "outside"
    (outside / "empty-incarnation").mkdir(parents=True)
    (root / "linked-pane").symlink_to(outside, target_is_directory=True)
    (root / PANE / "linked-inc").symlink_to(outside / "empty-incarnation", target_is_directory=True)
    attachment_store.clear_sent()
    store.sweep(now=time.time() + 400 * DAY)
    assert (outside / "empty-incarnation").is_dir(), "an empty folder OUTSIDE the store survived"
    assert outside.is_dir()


@pytest.mark.skipif(os.name == "nt",
                    reason="simulates a refused unlink with POSIX permission bits (chmod 0o500)")
def test_clear_sent_reports_only_what_was_really_deleted(tmp_path):
    import stat
    att = sent_image()
    inc = next(store.root().glob(f"{PANE}/*"))
    before = attachment_store.summary()
    inc.chmod(0o500)                                   # the folder refuses every unlink
    try:
        out = attachment_store.clear_sent()
        assert out == {"deleted": 0, "bytes": 0, "failed": 1}
        assert len(list(inc.glob(f"{att['id']}.*"))) == 3, "nothing was removed"
        assert attachment_store.summary()["sent"] == before["sent"] == 1
    finally:
        inc.chmod(stat.S_IRWXU)
    out = attachment_store.clear_sent()                # permissions back: it really goes now
    assert out["deleted"] == 1 and out["failed"] == 0 and out["bytes"] == before["sent_bytes"]


def test_a_picture_that_cannot_be_removed_keeps_its_record_for_the_next_run(tmp_path, monkeypatch):
    att = sent_image()
    real_unlink = Path.unlink

    def stubborn(self, *a, **k):
        if self.suffix == ".png" and not self.name.endswith(".thumb.png"):
            raise PermissionError("busy")
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", stubborn)
    out = attachment_store.clear_sent()
    assert out["deleted"] == 0 and out["failed"] == 1
    assert store.get(att["id"])["state"] == "sent", "the manifest stayed: the image is not forgotten"
    assert store.sweep(now=time.time() + 400 * DAY) == {"staged": 0, "sent": 0}
    # put ONLY unlink back (never monkeypatch.undo(): it would also lift the isolated-store env
    # and a Clear would then run against the operator's real store)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert store.root() == Path(os.environ["OBSERVATORY_ATTACHMENTS_DIR"])
    assert attachment_store.clear_sent()["deleted"] == 1


def test_summary_path_is_the_resolved_folder_without_creating_it(tmp_path, monkeypatch):
    real = tmp_path / "store"
    real.mkdir()
    link = tmp_path / "alias"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("OBSERVATORY_ATTACHMENTS_DIR", str(link))
    assert attachment_store.summary()["path"] == str(real.resolve())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OBSERVATORY_ATTACHMENTS_DIR", "rel/never-made")
    assert attachment_store.summary()["path"] == str((tmp_path / "rel" / "never-made").resolve())
    assert not (tmp_path / "rel").exists(), "reading the usage never creates the folder"

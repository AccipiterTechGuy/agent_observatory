"""Provider source visibility + the demoted screen path — stages 4/5 of the provider card.

Two surfaces:
  * /api/session_log always carries requested_source / effective_source / fallback_reason
    (and provider_health when the format gate stopped a pane) — fallback is visible, never
    silent, and an unregistered pane is labelled screen/screen rather than omitted.
  * the ~8s archive sweep: for a provider-bound pane it PARSES but writes NOTHING to the
    Conversation store (the parse feeds the divergence control); every other pane keeps the
    full writer; the tool/code lanes stay screen-derived for everyone this phase.
"""
from __future__ import annotations

import asyncio
import importlib

import pytest

from observatory import config
from chat_history import provider_session_registry as psr
from chat_history import store as chat_store


PANE = "beefcafe1234"


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    chat_store._DEDUP_CACHE.clear()
    yield d
    chat_store._DEDUP_CACHE.clear()


def _register(pane_id=PANE, effective="provider", reason="", stopped=False, diagnostic=""):
    psr.record_spawn(pane_id, {
        "cli": "claude", "session_uuid": "11111111-2222-4333-8444-555555555555",
        "requested_source": "provider", "effective_source": effective,
        "fallback_reason": reason, "cwd": "/tmp/x", "transcript_path": "/nonexistent/x.jsonl",
        "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": stopped, "diagnostic": diagnostic},
        "first_reply_written": False,
    })


# --------------------------------------------------------------------------- payload fields

def _get_session_log(appmod, addr):
    import httpx

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(f"/api/session_log/{addr}?tools=0")

    return asyncio.run(_go())


@pytest.fixture
def endpoint(monkeypatch, chatdir):
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: None)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes", lambda: [])
    pytest.importorskip("httpx")
    return appmod


def test_an_unregistered_pane_is_labelled_screen_not_silent(endpoint):
    r = _get_session_log(endpoint, "no-such-pane")
    body = r.json()
    assert body["requested_source"] == "screen"
    assert body["effective_source"] == "screen"
    assert body["fallback_reason"] == ""
    assert "provider_health" not in body


def test_a_provider_bound_pane_says_provider(endpoint):
    _register()
    body = _get_session_log(endpoint, PANE).json()
    assert body["requested_source"] == "provider"
    assert body["effective_source"] == "provider"
    assert body["fallback_reason"] == ""


def test_a_fallen_back_pane_carries_its_reason(endpoint):
    _register(effective="screen", reason="transcript_never_appeared")
    body = _get_session_log(endpoint, PANE).json()
    assert body["requested_source"] == "provider", "what was asked for stays visible"
    assert body["effective_source"] == "screen"
    assert body["fallback_reason"] == "transcript_never_appeared"


def test_a_health_stopped_pane_surfaces_the_diagnostic(endpoint):
    _register(stopped=True, diagnostic="unknown_record_types:12/40")
    body = _get_session_log(endpoint, PANE).json()
    assert body["effective_source"] == "provider"
    assert body["provider_health"] == {"stopped": True,
                                       "diagnostic": "unknown_record_types:12/40"}


def test_a_duplicate_record_identity_surfaces_through_the_ROUTE(endpoint):
    """2026-08-16 audit, rework #1 finding 1, at the surface the operator actually reads.

    A uuid that repeats with a CONFLICTING conversational identity is the one shape where the
    ownership walk would have to guess which record a child meant, so the lane freezes — and the
    freeze has to be legible from the payload, not only from a log line. `effective_source` stays
    provider (the lane is frozen, not handed to the screen), and `provider_health` names it."""
    _register(stopped=True, diagnostic="duplicate_record_identity:dddddddd")
    body = _get_session_log(endpoint, PANE).json()
    assert body["requested_source"] == "provider"
    assert body["effective_source"] == "provider", "a frozen lane is not a screen fallback"
    assert body["fallback_reason"] == ""
    assert body["provider_health"] == {
        "stopped": True, "diagnostic": "duplicate_record_identity:dddddddd"}


def test_an_ambiguous_SIDECAR_link_reaches_the_route_through_a_REAL_tick(endpoint, tmp_path):
    """2026-08-16 re-audit: the same gate, driven by the coordinator itself rather than a
    hand-set diagnostic, over the record class this card is about.

    Two `system` sidecars share one uuid and name different parents; the reply hanging off the
    later one would otherwise be resolved through the earlier one and appended to the wrong
    human turn, with the route reporting a perfectly healthy provider lane. The tick must stop
    first and the route must say why."""
    import json

    from chat_history import provider_coordinator as pc

    session = "11111111-2222-4333-8444-555555555555"
    dup = "dddddddd-0000-4000-8000-00000000000d"
    pane = {"pane_id": PANE, "addr": PANE, "pid": 4242, "runtime": "claude",
            "command": "claude", "cwd": "/tmp/x", "created_at": 1718524530.0,
            "process_start_time": 1718524530.0}

    def msg(rtype, uuid, parent, text):
        body = [{"type": "text", "text": text}] if rtype == "assistant" else text
        return {"type": rtype, "uuid": uuid, "parentUuid": parent, "sessionId": session,
                "isSidechain": False, "timestamp": "2026-08-16T02:00:00.000Z",
                "message": {"content": body}}

    def link(parent, subtype):
        return {"type": "system", "uuid": dup, "parentUuid": parent, "sessionId": session,
                "isSidechain": False, "subtype": subtype,
                "timestamp": "2026-08-16T02:00:00.000Z"}

    records = [msg("user", "11111111-0000-4000-8000-000000000001", None, "one"),
               msg("assistant", "22222222-0000-4000-8000-000000000002",
                   "11111111-0000-4000-8000-000000000001", "FIRST"),
               link("22222222-0000-4000-8000-000000000002", "turn_duration"),
               msg("user", "33333333-0000-4000-8000-000000000003", dup, "two"),
               msg("assistant", "44444444-0000-4000-8000-000000000004", dup,
                   "AMBIGUOUS-BEFORE-LATER-PARENT"),
               link("33333333-0000-4000-8000-000000000003", "scheduled_task_fire")]
    path = tmp_path / f"{session}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    psr.record_spawn(PANE, {
        "cli": "claude", "session_uuid": session, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "cwd": "/tmp/x",
        "transcript_path": str(path), "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""},
        # a reply is already durable, so this evidence FREEZES the lane rather than handing it
        # to the screen — the after-first-reply half of the one-evidence-two-outcomes door
        "first_reply_written": True,
    })
    chat_store.append_user_message(pane, "one", source="observatory_sendbox", input_seq=1)
    chat_store.append_user_message(pane, "two", source="observatory_sendbox", input_seq=2)

    assert pc.tick([pane])[PANE] == {"failed": f"duplicate_record_identity:{dup[:8]}"}
    body = _get_session_log(endpoint, PANE).json()
    assert body["effective_source"] == "provider", "a frozen lane is not a screen fallback"
    assert body["fallback_reason"] == ""
    assert body["provider_health"] == {
        "stopped": True, "diagnostic": f"duplicate_record_identity:{dup[:8]}"}
    assert "AMBIGUOUS-BEFORE-LATER-PARENT" not in "\n".join(body.get("lines") or [])


def test_an_unbound_pane_carries_its_pending_reason(endpoint):
    """The 2026-08-15 kimi mis-bind card's visible-pending mandate: an UNBOUND provider pane's
    payload says why it is still waiting — the live blank-panel experience is the bug."""
    psr.record_spawn(PANE, {
        "cli": "kimi", "session_uuid": "", "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "pending",
        "cwd": "/tmp/x", "transcript_path": "",
        "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": False,
    })
    psr.mark_binding_pending(PANE, "binding_pending:candidates=2,awaiting distinctive prompt")
    body = _get_session_log(endpoint, PANE).json()
    assert body["effective_source"] == "provider"
    assert body["binding_pending_reason"] == \
        "binding_pending:candidates=2,awaiting distinctive prompt"
    # a change in the pending reason busts the cache too (it is folded into _src_sig)
    psr.mark_binding_pending(PANE, "binding_pending:candidates=1,awaiting confirmation tick")
    body = _get_session_log(endpoint, PANE).json()
    assert body["binding_pending_reason"] == \
        "binding_pending:candidates=1,awaiting confirmation tick"
    # and it is retired by a terminal verdict
    psr.mark_fallback(PANE, "ledger_bind:ambiguous")
    body = _get_session_log(endpoint, PANE).json()
    assert "binding_pending_reason" not in body
    assert body["fallback_reason"] == "ledger_bind:ambiguous"


def test_a_bound_pane_holding_a_settled_reply_carries_its_hold_reason(endpoint):
    """The 2026-08-16 codex reply-loss card's visible-hold mandate: a pane that BOUND fine and is
    nonetheless serving less than the provider records hold says so in the payload. Silence here
    is the whole defect — live, a reply the provider had answered simply never appeared and every
    visible field read healthy."""
    _register()
    reason = ("reply_held:1 settled turn(s) not written; "
              "turn=1,reason=no_ledger_user_turn,prompt='tell me a long story'")
    psr.mark_reply_hold(PANE, reason)
    body = _get_session_log(endpoint, PANE).json()
    assert body["effective_source"] == "provider"
    assert body["hold_reason"] == reason
    # a change in the hold busts the cache too (it is folded into _src_sig)
    psr.mark_reply_hold(PANE, reason.replace("1 settled", "2 settled"))
    assert _get_session_log(endpoint, PANE).json()["hold_reason"].startswith("reply_held:2")
    # …and it retires when the coordinator writes the turn
    psr.mark_reply_hold(PANE, "")
    assert "hold_reason" not in _get_session_log(endpoint, PANE).json()


def test_the_UNOWNED_clause_reaches_the_payload_and_composes(endpoint):
    """The 2026-08-16 claude reply-loss card's own half of the same field. Reply text that the
    grouping can place in NO turn is a drop the operator must see — and when a settled turn is
    held at the same time, ONE field carries both clauses, so a glance answers the whole
    question. Same cache-busting and same retirement as the `reply_held:` clause."""
    _register()
    unowned = ("reply_unowned:1 reply record(s) belong to no turn; "
               "record=7d263347,text='BEACON'")
    psr.mark_reply_hold(PANE, unowned)
    body = _get_session_log(endpoint, PANE).json()
    assert body["effective_source"] == "provider"
    assert body["fallback_reason"] == "", "a dropped reply is not a binding failure"
    assert body["hold_reason"] == unowned
    both = ("reply_held:1 settled turn(s) not written; "
            "turn=1,reason=no_ledger_user_turn,prompt='hi' · " + unowned)
    psr.mark_reply_hold(PANE, both)                     # both clauses, one field, cache busted
    served = _get_session_log(endpoint, PANE).json()["hold_reason"]
    assert served.startswith("reply_held:1") and "reply_unowned:1" in served
    psr.mark_reply_hold(PANE, "")                       # …and the whole field retires together
    assert "hold_reason" not in _get_session_log(endpoint, PANE).json()


def test_the_hold_door_only_speaks_for_a_bound_provider_pane(endpoint):
    """An unbound pane's silence has its own field (`binding_pending_reason`) and a fallen-back
    pane holds nothing — the screen is its writer. Neither may grow a hold."""
    psr.record_spawn(PANE, {
        "cli": "codex", "session_uuid": "", "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "pending",
        "cwd": "/tmp/x", "transcript_path": "",
        "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""}, "first_reply_written": False,
    })
    psr.mark_reply_hold(PANE, "reply_held:1 settled turn(s) not written; turn=0,reason=x,prompt=''")
    assert "hold_reason" not in _get_session_log(endpoint, PANE).json()

    _register()                                     # bound; a hold lands…
    psr.mark_reply_hold(PANE, "reply_held:1 settled turn(s) not written; turn=0,reason=x,prompt=''")
    assert _get_session_log(endpoint, PANE).json()["hold_reason"].startswith("reply_held:1")
    psr.mark_fallback(PANE, "transcript_never_appeared")   # …and a terminal verdict retires it
    body = _get_session_log(endpoint, PANE).json()
    assert "hold_reason" not in body
    assert body["fallback_reason"] == "transcript_never_appeared"


def test_a_registry_change_busts_the_response_cache(endpoint):
    """The source triple can change with NO pane/store change (the coordinator marking a
    fallback) — the serialised-body cache must not pin the old answer."""
    _register()
    first = _get_session_log(endpoint, PANE).json()
    assert first["effective_source"] == "provider"
    psr.mark_fallback(PANE, "transcript_never_appeared")
    second = _get_session_log(endpoint, PANE).json()
    assert second["effective_source"] == "screen"
    assert second["fallback_reason"] == "transcript_never_appeared"


# ------------------------------------------------------------------- the sweep's demotion gate

def _sweep_once(monkeypatch, pane_id, *, screen_text):
    """Run one real _archive_chat_history_once over ONE fake claude pane, recording what the
    Conversation writer and the control check each saw."""
    from runtime import loops
    from chat_history import provider_coordinator as pc

    wrote, controlled, tools = [], [], []
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: [{"pane_id": pane_id, "agent_kind": "claude",
                                  "last_activity": None, "pane_width": 122, "pane_height": 43}])
    monkeypatch.setattr(loops.holo_terminal, "capture", lambda *a, **k: screen_text)
    monkeypatch.setattr(chat_store, "sync_messages",
                        lambda pane, lines, source=None: wrote.append((pane, lines, source)))
    monkeypatch.setattr(chat_store, "resolve_pane", lambda addr: {"pane_id": addr, "addr": addr})
    monkeypatch.setattr(pc, "screen_control_check",
                        lambda addr, lines: controlled.append((addr, lines)))
    monkeypatch.setattr(pc, "tick", lambda panes=None, **k: {})
    monkeypatch.setattr(loops, "_sync_code_and_tools",
                        lambda addr, kind, cap, pane: tools.append(addr))
    from chat_history import ledger_consumer
    monkeypatch.setattr(ledger_consumer, "consume_panes", lambda panes: [])
    loops._archive_watch.clear()
    loops._archive_chat_history_once()
    return wrote, controlled, tools


CLAUDE_SCREEN = "❯ hi\n\n● A screen-parsed reply that would normally be stored.\n"


def test_sweep_writes_nothing_for_a_provider_pane_but_still_controls(chatdir, monkeypatch):
    _register()
    wrote, controlled, tools = _sweep_once(monkeypatch, PANE, screen_text=CLAUDE_SCREEN)
    assert wrote == [], "the screen path wrote Conversation for a provider-bound pane"
    assert len(controlled) == 1 and controlled[0][0] == PANE, "the control check must still run"
    assert tools == [PANE], "tool/code lanes stay screen-derived this phase"


def test_sweep_keeps_the_full_writer_for_screen_panes(chatdir, monkeypatch):
    wrote, controlled, tools = _sweep_once(monkeypatch, "0ther999pane", screen_text=CLAUDE_SCREEN)
    assert len(wrote) == 1 and wrote[0][2] == "claude"
    assert controlled == []
    assert tools == ["0ther999pane"]


def test_sweep_keeps_the_full_writer_for_a_fallen_back_pane(chatdir, monkeypatch):
    _register(effective="screen", reason="transcript_never_appeared")
    wrote, controlled, _ = _sweep_once(monkeypatch, PANE, screen_text=CLAUDE_SCREEN)
    assert len(wrote) == 1, "a permanent fallback returns the pane to the screen writer"
    assert controlled == []


def test_sweep_keeps_a_health_stopped_pane_demoted(chatdir, monkeypatch):
    """A health stop freezes the provider lane; it must NOT quietly re-arm the screen writer
    (that would be a mid-session source switch)."""
    _register(stopped=True, diagnostic="drift")
    wrote, controlled, _ = _sweep_once(monkeypatch, PANE, screen_text=CLAUDE_SCREEN)
    assert wrote == []
    assert len(controlled) == 1


def test_a_coordinator_tick_failure_keeps_the_demotion_gate(chatdir, monkeypatch):
    from runtime import loops
    from chat_history import provider_coordinator as pc
    _register()
    wrote, controlled = [], []
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: [{"pane_id": PANE, "agent_kind": "claude",
                                  "last_activity": None, "pane_width": 122, "pane_height": 43}])
    monkeypatch.setattr(loops.holo_terminal, "capture", lambda *a, **k: CLAUDE_SCREEN)
    monkeypatch.setattr(chat_store, "sync_messages",
                        lambda pane, lines, source=None: wrote.append(pane))
    monkeypatch.setattr(chat_store, "resolve_pane", lambda addr: {"pane_id": addr, "addr": addr})
    monkeypatch.setattr(pc, "screen_control_check",
                        lambda addr, lines: controlled.append(addr))
    def _boom(panes=None, **k):
        raise RuntimeError("coordinator defect")
    monkeypatch.setattr(pc, "tick", _boom)
    monkeypatch.setattr(loops, "_sync_code_and_tools", lambda *a: None)
    from chat_history import ledger_consumer
    monkeypatch.setattr(ledger_consumer, "consume_panes", lambda panes: [])
    loops._archive_watch.clear()
    loops._archive_chat_history_once()
    assert wrote == [], "a tick failure re-armed the screen writer — the frozen-lane rule broke"
    assert controlled == [PANE]

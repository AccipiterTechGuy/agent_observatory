"""Train — an OPTIONAL second coder (CO2) the auditor can switch the run to.

Runs 2026-10-20_0004 and 2026-10-21_0001 are why: a cheap local coder started a large card well,
then could not finish it, and the run looped CO ⇄ AU with no progress until a human stopped it.
A loadout may now name ``CO2``; the auditor's ``bin/auditor switch-coder "<reason>"`` (or the
operator's ``trainctl switch-coder``), filed BEFORE the NEEDS_FIX that hands the work back, moves
the run's coder SEAT to CO2 for good. ``CO`` stays the logical pipeline step.

Same harness as ``test_conveyor_loop.py`` / ``test_conveyor_hold_resume.py`` (imported, not
copied): a throwaway store + run dir, a ``FakeSensor`` that always reads settled-idle, and a
scripted driver whose ``nudge`` makes the addressed SEAT post its line through the REAL generated
``bin/<token>`` CLI. CO2's pane is "spawned" by a fake ``spawn_and_brief_role`` that records its
bootstrap and joins through ``bin/coder2``; coder 1's stop is recorded instead of typed. Zero
panes, zero ptyd, zero LLMs.
"""
from __future__ import annotations

import json
import subprocess
import time

import pytest

from common.role_cli import role_command

import train_store as ts
from conveyor_engine import briefings, loop, panes as panes_mod, resume, runs, sensing, transitions
from conveyor_engine.loop import ConveyorLoop
from observatory import config
from test_conveyor_hold_resume import HoldDriver, _git, operator_rules
from test_conveyor_loop import FakeClock, FakeSensor, _ctx, env  # noqa: F401 — `env` fixture
from test_trainctl import _run as _cli_run, cli  # noqa: F401 — `cli` fixture

_CFG = {
    "agents": {
        "claude": {"setup_template": ["/model {model}", "/effort {effort}"],
                   "models": ["opus", "sonnet", "haiku"],
                   "efforts": ["low", "medium", "high"]},
        "codex": {"setup_template": ["/model {model}", "/effort {effort}"],
                  "models": ["gpt-6-luna", "gpt-6.1-sol"],
                  "efforts": ["low", "medium", "high", "ultra"],
                  "efforts_by_model": {"gpt-6-luna": ["low", "medium", "high"],
                                       "gpt-6.1-sol": ["low", "medium", "high", "ultra"]}},
        "hermes": {"setup_template": ["/model {model}"], "models": ["qwen-local"], "efforts": []},
    },
    "role_defaults": {
        "SU": {"agent": "claude", "model": "opus", "effort": "high"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    },
}

BASE_LOADOUT = {
    "SU": {"agent": "claude", "model": "opus", "effort": "high"},
    "CO": {"agent": "hermes", "model": "qwen-local", "effort": "auto"},
    "AU": {"agent": "codex", "model": "gpt-6-luna", "effort": "low"},
}
CO2 = {"agent": "claude", "model": "sonnet", "effort": "high"}


@pytest.fixture
def co2env(env):
    """``env`` (throwaway store + run dir, zero poll cadence) plus a real agent_config."""
    (env / "train" / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    return env


def _write_card(slug, *, co2=True, status="on_rails", crew_id="", repo_path="~/x"):
    ts._cards_dir().mkdir(parents=True, exist_ok=True)
    lo = {**BASE_LOADOUT, **({"CO2": dict(CO2)} if co2 else {})}
    card = {"slug": slug, "title": slug, "status": status, "sealed": True, "track": None,
            "repo_path": repo_path, "order": 0.0, "spec": "build the worm game", "loadout": lo,
            "crew_id": crew_id, "created_at": "2026-10-24T00:00:00+03:00"}
    ts._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
    return ts.read_card(slug)


def _bin(rid, tok):
    return str(runs.run_dir(rid) / "bin" / tok)


def _depart(env, slug, rid):
    """Depart the card (🚉→🚂), build its run dir from the card's loadout (bin/coder2 only with a
    CO2), write the briefings, prejoin the three roles and record their panes."""
    transitions.depart(slug, rid)
    card = ts.read_card(slug)
    runs.prepare_run(rid, card_slug=slug, workspace=str(env / "wt"), roles=card["loadout"],
                     status="departing")
    briefings.write_briefings(card, _ctx(env, rid))
    for tok in ("coder", "auditor", "supervisor"):
        subprocess.run([_bin(rid, tok), "join"], check=True)
    runs.set_panes(rid, {"CO": "sid-co", "AU": "sid-au", "SU": "sid-su"})


class SeatDriver(HoldDriver):
    """``HoldDriver`` addressed by SEAT (CO2 has its own script) plus ``("switch", reason)``:
    the auditor's ``bin/auditor switch-coder``. Pane ids are ``sid-<seat>``."""

    def __init__(self, run_id, script):
        super().__init__(run_id, script)
        self.handles = {}

    def pane_id(self, role):
        return f"sid-{role.lower()}"

    def _respond(self, role):
        actions = self.script.get(role)
        if actions and actions[0][0] == "switch":
            step = actions.pop(0)
            subprocess.run([str(self._bin / runs.ROLE_TOKEN[role]), "switch-coder", step[1]],
                           check=True)
            return
        super()._respond(role)


class Panes:
    """The fake pane world: lazily spawned seats (bootstrap recorded, join through their own bin,
    then they act on their first poll — the bootstrap IS their turn) and recorded stops."""

    def __init__(self, monkeypatch, rid, *, act_on_boot=True):
        self.rid, self.act_on_boot = rid, act_on_boot
        self.spawned, self.stopped, self.booting = [], [], []
        self.drv = None
        self.hook = None
        monkeypatch.setattr(loop.panes, "spawn_and_brief_role", self._spawn)
        monkeypatch.setattr(loop.panes, "stop_run_panes", self._stop)

    def _spawn(self, role, card, ctx, transport, briefing_for=None):
        self.spawned.append((role, briefing_for(role, card, ctx), dict(card["loadout"][role])))
        subprocess.run([_bin(self.rid, runs.ROLE_TOKEN[role]), "join"], check=True)
        if self.act_on_boot:
            self.booting.append(role)
        return panes_mod.PaneHandle(role=role, runtime=card["loadout"][role]["agent"],
                                    session_id=f"sid-{role.lower()}", cwd="")

    def _stop(self, panes_map, transport, *, message="", audit=None, roles=None, card=None):
        assert roles == ("CO",)                 # coder 1 alone — no "skipped" line per other seat
        self.stopped.append((dict(panes_map), message))
        return list(panes_map)

    def sleep(self, *_a):
        while self.booting:
            self.drv._respond(self.booting.pop(0))
        if self.hook:
            self.hook()


def _engine(env, slug, rid, drv, world, *, clock=None, sleep=None):
    world.drv = drv
    handles = {r: panes_mod.PaneHandle(role=r, runtime="claude", session_id=f"sid-{r.lower()}",
                                       cwd="") for r in ("CO", "AU", "SU")}
    drv.handles = dict(handles)
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, rid), driver=drv,
                       sensor=FakeSensor(), clock=clock or time.time,
                       sleep=sleep or world.sleep, transport=object(), pane_handles=handles)
    eng._fresh_spawn.clear()       # scripted seats act when nudged — every turn gets its prompt
    return eng


def _log(rid):
    return runs.log_path(rid).read_text(encoding="utf-8")


def _roles(drv):
    return [r for r, _ in drv.calls]


# =============================================================== 1. the loadout: store + CLI
def test_store_sets_clamps_and_clears_co2_and_a_card_without_it_is_unchanged(co2env):
    card = ts.create_card(title="worm")
    assert set(card["loadout"]) == {"SU", "CO", "AU"}              # no CO2 key at all
    assert set(card["roles"]) == {"SU", "CO", "AU"}
    lo = {**card["loadout"], "CO2": {"agent": "codex", "model": "gpt-6-luna", "effort": "ultra"}}
    card = ts.update_card(card["slug"], loadout=lo)
    # set: a real agent; ultra is not luna's — clamped to auto exactly like CO's would be
    assert card["loadout"]["CO2"] == {"agent": "codex", "model": "gpt-6-luna", "effort": "auto"}
    assert card["roles"]["CO2"] == "codex"
    card = ts.update_card(card["slug"], loadout={**lo, "CO2": {"agent": "claude",
                                                              "model": "nope"}})
    assert card["loadout"]["CO2"] == {"agent": "claude", "model": "auto", "effort": "auto"}
    for unset in (None, {}):                                        # null / {} both clear it
        card = ts.update_card(card["slug"], loadout={**card["loadout"], "CO2": unset})
        assert "CO2" not in card["loadout"] and "CO2" not in card["roles"]
    card = ts.update_card(card["slug"], loadout=lo)
    card = ts.update_card(card["slug"], loadout={k: card["loadout"][k] for k in ("SU", "CO", "AU")})
    assert "CO2" not in card["loadout"]                             # absent = unset
    for bad, says in (({"model": "opus"}, "needs a real agent"),
                      ({"agent": "auto"}, "needs a real agent"),
                      ("claude", "must be an object")):
        with pytest.raises(ts.InvalidField, match=says):
            ts.update_card(card["slug"], loadout={**card["loadout"], "CO2": bad})
    with pytest.raises(ts.InvalidField, match="unknown role key: 'CO3'"):
        ts.update_card(card["slug"], loadout={**card["loadout"], "CO3": {"agent": "claude"}})
    assert ts.describe()["optional_role_keys"] == ["CO2"]
    assert ts.describe()["role_keys"] == ["SU", "CO", "AU"]       # still exactly three


def test_editing_co2_unseals_like_any_loadout_edit(co2env, tmp_path):
    card = ts.create_card(title="sealme")
    (tmp_path / "repo").mkdir()
    ts.update_card(card["slug"], repo_path=str(tmp_path / "repo"))
    assert ts.update_card(card["slug"], sealed=True)["sealed"] is True
    card = ts.update_card(card["slug"], loadout={**card["loadout"], "CO2": dict(CO2)})
    assert card["sealed"] is False


def test_loadout_warning_when_co2_and_au_share_agent_and_model(co2env):
    same = {**BASE_LOADOUT, "CO2": {"agent": "codex", "model": "gpt-6-luna", "effort": "high"}}
    w = ts.loadout_warnings(same)
    assert len(w) == 1 and "the auditor would check its own model's work" in w[0]
    assert "codex:gpt-6-luna" in w[0]
    assert ts.loadout_warnings({**BASE_LOADOUT, "CO2": dict(CO2)}) == []
    assert ts.loadout_warnings(BASE_LOADOUT) == []


def test_trainctl_loadout_sets_shows_clears_co2_and_seal_warns(cli, tmp_path):
    code, out, err = _cli_run(cli, ["add", "--title", "worm", "--repo", str(tmp_path)])
    assert code == 0, err
    slug = out.split()[1]
    code, out, err = _cli_run(cli, ["loadout", slug, "CO2=claude:haiku:low"])
    assert code == 0, err
    assert "CO2=claude:haiku:low" in out and "warning" not in out
    # a later edit of another role keeps CO2 (it is resent), a partial CO2 edit keeps its agent
    assert _cli_run(cli, ["loadout", slug, "CO=claude:sonnet"])[0] == 0
    code, out, _ = _cli_run(cli, ["loadout", slug, "CO2=::medium"])
    assert "CO2=claude:haiku:medium" in out
    code, out, _ = _cli_run(cli, ["show", slug])
    assert "CO2=claude:haiku:medium" in out
    code, out, _ = _cli_run(cli, ["list"])
    assert "CO2=claude:haiku:medium" in out
    # CO2 on the auditor's agent:model: the edit and the seal WARN, and seal anyway
    code, out, _ = _cli_run(cli, ["loadout", slug, "AU=claude:haiku", "CO2=claude:haiku"])
    assert "⚠ warning: CO2 and AU are the same agent:model (claude:haiku)" in out
    code, out, err = _cli_run(cli, ["seal", slug])
    assert code == 0, err
    assert f"sealed {slug}" in out and "the auditor would check its own model's work" in out
    code, out, _ = _cli_run(cli, ["show", slug, "--json"])
    assert json.loads(out)["sealed"] is True
    # CO2=none clears it (and unseals, like any loadout edit); the line no longer names it
    code, out, _ = _cli_run(cli, ["loadout", slug, "CO2=none"])
    assert code == 0 and "CO2" not in out
    card = json.loads(_cli_run(cli, ["show", slug, "--json"])[1])
    assert "CO2" not in card["loadout"] and card["sealed"] is False
    code, out, _ = _cli_run(cli, ["seal", slug])
    assert "warning" not in out
    # a CO2 without an agent is the server's refusal; an unknown role the client's
    code, _o, err = _cli_run(cli, ["loadout", slug, "CO2=:opus"])
    assert code == 1 and "needs a real agent" in err
    code, _o, err = _cli_run(cli, ["loadout", slug, "CO3=claude"])
    assert code == 1 and "unknown role 'CO3'" in err and "SU/CO/AU/CO2" in err


def test_current_role_never_sticks_on_co2():
    from api.train import _current_role
    assert _current_role({"panes": {"CO": "a", "AU": "b", "SU": "c", "CO2": "d"}}) == "SU"
    assert _current_role({"panes": {"CO": "a", "AU": "b", "CO2": "d"}}) == "AU"
    assert _current_role({"panes": {"CO": "a", "CO2": "d"}}) == "CO"
    assert _current_role({"panes": {"CO": "a", "CO2": "d"}, "panes_closed": {"CO": "x"}}) == "CO"
    assert _current_role({"panes": {"CO": "a", "AU": "b"}}) == "AU"          # unchanged


# ================================================= 2. switch-coder: the auditor and the operator
def test_bin_switch_coder_is_auditor_only_needs_a_reason_and_co2_and_works_once(co2env):
    rid = "2026-10-24_0101"
    _write_card("sw", co2=True)
    _depart(co2env, "sw", rid)
    assert (runs.run_dir(rid) / "bin" / "coder2").is_file()
    for tok in ("coder", "supervisor", "coder2"):
        r = subprocess.run([_bin(rid, tok), "switch-coder", "x"], capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 2 and "auditor-only" in r.stderr
    r = subprocess.run([_bin(rid, "auditor"), "switch-coder"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 2 and "usage: switch-coder" in r.stderr
    r = subprocess.run([_bin(rid, "auditor"), "switch-coder", "coder 1 is stuck on the selftest"],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert "(auditor): CODER SWITCH: coder 1 is stuck on the selftest" in _log(rid)
    r = subprocess.run([_bin(rid, "auditor"), "switch-coder", "again"], capture_output=True,
                       text=True, encoding="utf-8")
    assert r.returncode == 2 and "already switched" in r.stderr
    assert _log(rid).count("CODER SWITCH:") == 1
    hit = sensing.scan_coder_switch(runs.log_path(rid))
    assert (hit["role"], hit["reason"]) == ("auditor", "coder 1 is stuck on the selftest")


def test_bin_switch_coder_refused_without_co2_and_no_coder2_wrapper(co2env):
    rid = "2026-10-24_0102"
    _write_card("nosw", co2=False)
    _depart(co2env, "nosw", rid)
    assert not (runs.run_dir(rid) / "bin" / "coder2").exists()
    assert not (runs.run_dir(rid) / "briefing_coder2.md").exists()
    r = subprocess.run([_bin(rid, "auditor"), "switch-coder", "x"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 2 and "no second coder" in r.stderr
    assert "CODER SWITCH" not in _log(rid)


def test_scan_coder_switch_is_leading_token_from_auditor_or_operator_only(co2env):
    rid = "2026-10-24_0103"
    _write_card("scan", co2=True)
    _depart(co2env, "scan", rid)
    subprocess.run([_bin(rid, "coder"), "log", "CODER SWITCH: I would like a stronger coder"],
                   check=True)
    subprocess.run([_bin(rid, "auditor"), "log", "I might file CODER SWITCH: later"], check=True)
    assert sensing.scan_coder_switch(runs.log_path(rid)) is None
    runs.append_operator_entry(rid, "CODER SWITCH: operator says so")
    hit = sensing.scan_coder_switch(runs.log_path(rid))
    assert (hit["role"], hit["reason"]) == ("operator", "operator says so")


def test_operator_switch_coder_once_refused_without_co2_and_on_a_shipped_run(cli, monkeypatch,
                                                                             tmp_path):
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    rid, rid2 = "2026-10-24_0104", "2026-10-24_0105"
    _write_card("opsw", co2=True, status="in_progress", crew_id=rid)
    runs.prepare_run(rid, card_slug="opsw", workspace=str(tmp_path), status="running",
                     roles=ts.read_card("opsw")["loadout"])
    code, out, err = _cli_run(cli, ["switch-coder", "opsw", "coder 1 looped three rounds"])
    assert code == 0, err
    assert "Operator (operator): CODER SWITCH: coder 1 looped three rounds" in _log(rid)
    assert "its next coder step goes to coder 2" in out
    code, _o, err = _cli_run(cli, ["switch-coder", "opsw", "again"])
    assert code == 1 and "already switched" in err
    assert _log(rid).count("CODER SWITCH") == 1
    _write_card("opno", co2=False, status="in_progress", crew_id=rid2)
    runs.prepare_run(rid2, card_slug="opno", workspace=str(tmp_path), status="running",
                     roles=ts.read_card("opno")["loadout"])
    code, _o, err = _cli_run(cli, ["switch-coder", "opno", "x"])
    assert code == 1 and "has no second coder" in err
    runs.set_status(rid2, "shipped")
    _write_card("opno", co2=True, status="shipped", crew_id=rid2)
    code, _o, err = _cli_run(cli, ["switch-coder", "opno", "x"])
    assert code == 1 and "no live run" in err
    with pytest.raises(resume.ResumeRefused, match="empty reason"):
        resume.switch_coder_card("opsw", "  ")


# ===================================================== 3. briefings: the AU paragraph, CO2's own
def test_au_briefing_carries_the_switch_paragraph_only_with_co2(co2env):
    ctx = _ctx(co2env, "2026-10-24_0110")
    with_co2 = briefings.render_au_briefing(_write_card("auyes", co2=True), ctx)
    assert f'`{role_command(ctx.run_dir, "auditor")} switch-coder "<reason>"`' in with_co2
    assert "switch to\ncoder 2 BEFORE filing NEEDS_FIX" in with_co2
    assert "this run has a second coder: claude:sonnet" in with_co2
    assert "Once only" in with_co2
    assert (f'Switch the run to coder 2 (BEFORE a NEEDS_FIX — once only): '
            f'`{role_command(ctx.run_dir, "auditor")} switch-coder "reason"`') in with_co2
    without = briefings.render_au_briefing(_write_card("auno", co2=False), ctx)
    assert "switch-coder" not in without and "coder 2" not in without.lower()
    assert "second coder" not in without


def test_co_briefing_is_unchanged_and_co2_gets_its_own_seat_briefing(co2env):
    ctx = _ctx(co2env, "2026-10-24_0111")
    card = _write_card("brief", co2=True)
    co = briefings.render_co_briefing(card, ctx)
    assert co.startswith(f"# Coding session {ctx.run_id} — you are the CODER (coder)\n\n**Goal")
    assert "coder2" not in co
    co2 = briefings.render_for("CO2", card, ctx)
    assert co2.startswith(f"# Coding session {ctx.run_id} — you are the CODER 2 — the second "
                          f"coder (coder2)")
    assert f"`{role_command(ctx.run_dir, 'coder2')} done \"summary\"`" in co2
    assert "keep what works, fix what is broken" in co2 and "coder_notes.md" in co2
    rid = "2026-10-24_0112"
    runs.prepare_run(rid, card_slug="brief", workspace="/wt", roles=card["loadout"])
    out = briefings.write_briefings(card, _ctx(co2env, rid))
    assert sorted(out) == ["AU", "CO", "CO2", "SU"]
    assert (runs.run_dir(rid) / "briefing_coder2.md").is_file()


# ======================================================= 4. routing after a switch — the core path
def test_au_switch_then_needs_fix_reaches_co2_co1_stopped_and_su_needs_fix_reaches_co2(co2env,
                                                                                      monkeypatch):
    rid = "2026-10-24_0201"
    _write_card("core", co2=True)
    _depart(co2env, "core", rid)
    world = Panes(monkeypatch, rid)
    drv = SeatDriver(rid, {
        "CO": [("done", "v1 — selftest still red")],
        "AU": [("seq", [("switch", "coder 1 failed the selftest three rounds"),
                        ("verdict", "NEEDS_FIX", "selftest still exits 1 on an empty board")]),
               ("verdict", "PASS", "selftest green"), ("verdict", "PASS", "README too")],
        "CO2": [("done", "fixed the empty-board crash"), ("done", "added the README")],
        "SU": [("verdict", "NEEDS_FIX", "the README is missing"), ("verdict", "PASS", "ok")],
    })
    status = _engine(co2env, "core", rid, drv, world).run()
    assert status == loop.SHIPPED, _log(rid)
    # CO1 had exactly its first turn; every coder route after the switch went to CO2 — the AU
    # NEEDS_FIX (its first turn rides the spawn bootstrap) and the SU NEEDS_FIX (prompted)
    assert _roles(drv) == ["CO", "AU", "AU", "SU", "CO2", "AU", "SU"]
    assert "the README is missing" in _log(rid)
    su_fix_prompt = drv.calls[4][1]
    assert f"{role_command(runs.run_dir(rid), 'coder2')} status" in su_fix_prompt
    # CO2 was spawned lazily with ITS loadout and a bootstrap = briefing pointer + takeover note
    assert [(r, lo) for r, _b, lo in world.spawned] == [("CO2", CO2)]
    boot = world.spawned[0][1]
    assert "briefing_coder2.md" in boot and f"{role_command(runs.run_dir(rid), 'coder2')} join" in boot
    assert "You take over from coder 1, which could not finish" in boot
    assert "coder 1 failed the selftest three rounds" in boot
    assert "DECISION: NEEDS_FIX — selftest still exits 1 on an empty board" in boot   # verbatim
    assert "keep what works, fix what is broken, finish what is missing; no redesign" in boot
    # CO1's pane was stopped (ESC + the switch line), exactly once, and stays recorded
    assert world.stopped == [({"CO": "sid-co"}, panes_mod.CODER_SWITCH_MESSAGE)]
    run = runs.read_run(rid)
    assert run["panes"]["CO"] == "sid-co" and run["panes"]["CO2"] == "sid-co2"
    sw = run["coder_switch"]
    assert (sw["by"], sw["reason"]) == ("auditor", "coder 1 failed the selftest three rounds")
    assert isinstance(sw["index"], int) and sw["at"]
    text = _log(rid)
    assert "coder switch: CO → CO2 — coder 1 failed the selftest three rounds" in text
    assert text.count("routing back to coder (rework #") == 2          # the literal is unchanged
    # the switch record survives every later run.json write (set_status / set_panes / ship)
    assert run["status"] == "shipped"
    # and the switched-out coder 1 may write nothing any more
    r = subprocess.run([_bin(rid, "coder"), "done", "late"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 2 and "switched to coder 2" in r.stderr
    assert subprocess.run([_bin(rid, "coder"), "status"], capture_output=True).returncode == 0


def test_co1_lines_after_the_switch_route_nothing(co2env, monkeypatch):
    """A coder-1 ``DONE:``, ``BLOCKER:`` and operator QUESTION that land after the switch (here
    written straight into the log, past the bin's refusal) never complete CO2's turn, never stop
    the run, never hold it."""
    rid = "2026-10-24_0202"
    _write_card("mute", co2=True)
    _depart(co2env, "mute", rid)
    world = Panes(monkeypatch, rid, act_on_boot=False)
    drv = SeatDriver(rid, {
        "CO": [("done", "v1")],
        "AU": [("seq", [("switch", "stuck"), ("verdict", "NEEDS_FIX", "fix it")]),
               ("verdict", "PASS")],
        "CO2": [("done", "fixed")],
        "SU": [("verdict", "PASS", "ok")],
    })
    polls = {"n": 0, "au_calls_at_k": None}

    def hook():
        if "CO2" not in drv.handles:
            return
        polls["n"] += 1
        if polls["n"] == 1:
            for text in ("DONE: coder 1 claims it finished", "BLOCKER: coder 1 gives up",
                         "QUESTION: OPERATOR: may coder 1 stop?"):
                runs.append_log(rid, "Coder", "coder", text)
        if polls["n"] == 6:
            polls["au_calls_at_k"] = _roles(drv).count("AU")
            drv._respond("CO2")                                    # coder 2's real handoff
    world.hook = hook
    status = _engine(co2env, "mute", rid, drv, world).run()
    assert status == loop.SHIPPED, _log(rid)
    assert polls["au_calls_at_k"] == 1                # nothing advanced on coder 1's DONE
    assert "adjudication" not in _log(rid) and "HOLD" not in _log(rid)
    assert _roles(drv) == ["CO", "AU", "AU", "SU"]


def test_verdict_before_switch_goes_to_co1_and_the_switch_takes_effect_next_coder_step(co2env,
                                                                                      monkeypatch):
    rid = "2026-10-24_0203"
    _write_card("order", co2=True)
    _depart(co2env, "order", rid)
    world = Panes(monkeypatch, rid)
    drv = SeatDriver(rid, {
        "CO": [("done", "v1"), ("done", "v2 — coder 1 answered round 1")],
        "AU": [("seq", [("verdict", "NEEDS_FIX", "round one: tests fail"),
                        ("switch", "filed after the verdict")]),
               ("verdict", "NEEDS_FIX", "round two: still failing"),
               ("verdict", "PASS")],
        "CO2": [("done", "fixed round two")],
        "SU": [("verdict", "PASS", "ok")],
    })
    status = _engine(co2env, "order", rid, drv, world).run()
    assert status == loop.SHIPPED, _log(rid)
    # round one (its verdict filed BEFORE the switch) went to coder 1, which could still answer;
    # round two went to coder 2 (its first turn riding the spawn bootstrap)
    assert _roles(drv) == ["CO", "AU", "CO", "AU", "AU", "SU"]
    assert f"{role_command(runs.run_dir(rid), 'coder')} status" in drv.calls[2][1]       # coder 1's own prompt
    assert [r for r, _b, _l in world.spawned] == ["CO2"]
    boot = world.spawned[0][1]
    assert "DECISION: NEEDS_FIX — round two: still failing" in boot
    assert "round one" not in boot
    text = _log(rid)
    assert text.index("v2 — coder 1 answered round 1") < text.index("coder switch: CO → CO2")
    assert runs.read_run(rid)["coder_switch"]["reason"] == "filed after the verdict"


def test_overruled_blocker_after_a_switch_goes_to_co2(co2env, monkeypatch):
    rid = "2026-10-24_0204"
    _write_card("overrule", co2=True)
    _depart(co2env, "overrule", rid)
    world = Panes(monkeypatch, rid)
    drv = SeatDriver(rid, {
        "CO": [("done", "v1")],
        "AU": [("seq", [("switch", "stuck"), ("verdict", "NEEDS_FIX", "fix it")]),
               ("verdict", "PASS")],
        "CO2": [("blocker", "the spec forbids curses?"), ("done", "used curses as the spec says")],
        "SU": [("adjudicate", "OVERRULED", "the spec REQUIRES curses — carry on"),
               ("verdict", "PASS", "ok")],
    })
    status = _engine(co2env, "overrule", rid, drv, world).run()
    assert status == loop.SHIPPED, _log(rid)
    assert _roles(drv) == ["CO", "AU", "SU", "CO2", "AU", "SU"]
    assert "OVERRULED" in drv.calls[3][1] and "carry on" in drv.calls[3][1]


def test_hold_to_co_and_an_operator_question_after_a_switch_go_to_co2(co2env, monkeypatch):
    rid = "2026-10-24_0205"
    _write_card("held", co2=True)
    _depart(co2env, "held", rid)
    world = Panes(monkeypatch, rid)
    drv = SeatDriver(rid, {
        "CO": [("done", "v1")],
        "AU": [("seq", [("switch", "stuck"), ("verdict", "NEEDS_FIX", "fix it")]),
               ("verdict", "PASS")],
        "CO2": [("blocker", "which board size?"),
                ("question", "OPERATOR: may the worm wrap at the edges?"),
                ("done", "20x20, wraps")],
        "SU": [("hold", "CO", "which board size?"), ("verdict", "PASS", "ok")],
    })
    rulings = {"n": 0}

    def hook():
        if runs.is_held(rid):
            rulings["n"] += 1
            operator_rules(rid, f"OPERATOR RULING: ruling #{rulings['n']} — "
                                f"{'20x20' if rulings['n'] == 1 else 'yes, wrap'}")
    world.hook = hook
    status = _engine(co2env, "held", rid, drv, world).run()
    assert status == loop.SHIPPED, _log(rid)
    # CO2's blocker → SU HOLD --to CO → the ruling to CO2; CO2's operator question → held → the
    # ruling to CO2 again. Coder 1 was never prompted after its first turn.
    assert _roles(drv) == ["CO", "AU", "SU", "CO2", "CO2", "AU", "SU"]
    assert "ruling #1 — 20x20" in drv.calls[3][1]
    assert "ruling #2 — yes, wrap" in drv.calls[4][1]
    assert "the ruling goes to the coder2" in _log(rid)


def test_the_120s_redelivery_nudge_goes_to_co2(co2env, monkeypatch):
    """CO2's bootstrap carried its first turn, but its pane never did anything: the delivery
    net re-sends the turn prompt once — to CO2, not to coder 1."""
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 900.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 3600.0)
    rid = "2026-10-24_0206"
    _write_card("renudge", co2=True)
    _depart(co2env, "renudge", rid)
    world = Panes(monkeypatch, rid, act_on_boot=False)     # the fresh CO2 stalls
    drv = SeatDriver(rid, {
        "CO": [("done", "v1")],
        "AU": [("seq", [("switch", "stuck"), ("verdict", "NEEDS_FIX", "fix it")]),
               ("verdict", "PASS")],
        "CO2": [("done", "fixed after the re-delivery")],
        "SU": [("verdict", "PASS", "ok")],
    })
    status = _engine(co2env, "renudge", rid, drv, world, clock=FakeClock(step=1.0)).run()
    assert status == loop.SHIPPED, _log(rid)
    assert _roles(drv) == ["CO", "AU", "CO2", "AU", "SU"]
    assert f"{role_command(runs.run_dir(rid), 'coder2')} status" in drv.calls[2][1]
    assert "coder2: no activity and no entry" in _log(rid)


# ============================================================== 5. a card WITHOUT CO2: unchanged
def test_a_card_without_co2_ignores_a_hand_typed_switch_and_writes_no_trace(co2env, monkeypatch):
    rid = "2026-10-24_0301"
    _write_card("plain", co2=False)
    _depart(co2env, "plain", rid)
    world = Panes(monkeypatch, rid)
    drv = SeatDriver(rid, {
        "CO": [("done", "v1"), ("done", "v2")],
        "AU": [("seq", [("log", "CODER SWITCH: typed by hand"), ("verdict", "NEEDS_FIX", "x")]),
               ("verdict", "PASS")],
        "SU": [("verdict", "PASS", "ok")],
    })
    status = _engine(co2env, "plain", rid, drv, world).run()
    assert status == loop.SHIPPED
    assert _roles(drv) == ["CO", "AU", "CO", "AU", "SU"]
    assert world.spawned == [] and world.stopped == []
    run = runs.read_run(rid)
    assert "coder_switch" not in run and set(run["panes"]) == {"CO", "AU", "SU"}
    assert "coder switch" not in _log(rid)
    assert "switch-coder" not in (runs.run_dir(rid) / "briefing_auditor.md").read_text(encoding="utf-8")


# =========================================================== 6. resume after a switch stays on CO2
def _ended_co2_run(env, slug, rid, lines, *, coder_switch=None, panes=None):
    """A CO2 card whose last run ENDED blocked, on a REAL git worktree + branch. ``lines`` are
    ``(token, text)`` entries: ``switch`` runs ``bin/auditor switch-coder``; anything else is
    ``bin/<token> log``."""
    repo = env / f"repo_{slug}"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m",
         "base", cwd=repo)
    wt = repo / ".train-worktrees" / rid
    _git("worktree", "add", "-q", "-b", f"train/{rid}", str(wt), cwd=repo)
    _write_card(slug, co2=True)
    transitions.depart(slug, rid)
    transitions.block(slug, "⏹ Stopped by operator")
    card = ts.read_card(slug)
    runs.prepare_run(rid, card_slug=slug, workspace=str(wt), status="blocked",
                     branch=f"train/{rid}", repo_root=str(repo), roles=card["loadout"])
    briefings.write_briefings(card, _ctx(env, rid))
    for tok in ("coder", "auditor", "supervisor"):
        subprocess.run([_bin(rid, tok), "join"], check=True)
    for tok, text in lines:
        if tok == "switch":
            subprocess.run([_bin(rid, "auditor"), "switch-coder", text], check=True)
        else:
            subprocess.run([_bin(rid, tok), "log", text], check=True)
    if coder_switch is not None:
        runs.set_coder_switch(rid, coder_switch)
    runs.set_panes(rid, panes or {"CO": "sid-co", "AU": "sid-au", "SU": "sid-su"})
    return wt


def _resume(drv, slug, world, *, live_ids):
    from conveyor_engine import runlock
    world.drv = drv
    plan = resume.claim_resume(slug)
    handles = resume.attach_panes(plan, live_ids=set(live_ids))
    drv.handles = dict(handles)
    try:
        return plan, handles, resume.drive(plan, driver=drv, transport=object(),
                                           pane_handles=handles, sensor=FakeSensor(),
                                           sleep=world.sleep, merge_enabled=False)
    finally:
        runlock.release(plan.run_id, plan.lane)


def test_a_stopped_run_resumed_after_the_switch_stays_on_co2(co2env, monkeypatch):
    rid = "2026-10-24_0401"
    _ended_co2_run(co2env, "resumed", rid, [
        ("coder", "DONE: v1"),
        ("switch", "coder 1 looped"),
        ("auditor", "DECISION: NEEDS_FIX — fix the crash"),
        ("coder2", "joined, ready."),
        ("coder2", "DONE: crash fixed"),
        ("auditor", "DECISION: PASS — fine"),
        ("supervisor", "DECISION: NEEDS_FIX — the README is missing"),
    ], coder_switch={"index": 5, "by": "auditor", "reason": "coder 1 looped", "at": "x"},
        panes={"CO": "sid-co", "AU": "sid-au", "SU": "sid-su", "CO2": "sid-co2"})
    world = Panes(monkeypatch, rid)
    drv = SeatDriver(rid, {"CO2": [("done", "README added")], "AU": [("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "ok")]})
    plan, handles, status = _resume(drv, "resumed", world,
                                    live_ids={"sid-co", "sid-co2", "sid-au", "sid-su"})
    assert (plan.role, plan.reason) == ("CO", "the supervisor's NEEDS_FIX")
    assert sorted(handles) == ["AU", "CO2", "SU"]           # coder 1 is never re-attached
    assert status == loop.SHIPPED, _log(rid)
    assert _roles(drv) == ["CO2", "AU", "SU"]               # coder 1 never prompted
    assert "the README is missing" in drv.calls[0][1]
    assert world.spawned == [] and world.stopped == []      # nothing re-spawned, no second stop
    text = _log(rid)
    assert "at the coder2, from the supervisor's NEEDS_FIX" in text
    assert text.count("coder switch: CO → CO2") == 0        # acted on before the stop, not again
    assert runs.read_run(rid)["coder_switch"]["reason"] == "coder 1 looped"


def test_resume_acts_on_a_switch_the_engine_never_saw_and_spawns_co2(co2env, monkeypatch):
    """The auditor switched + filed NEEDS_FIX, then the run was stopped before its coder step:
    run.json has no ``coder_switch``. The resume reads the switch from the LOG, records it, stops
    coder 1 and spawns CO2 with the takeover note and the resume's verdict."""
    rid = "2026-10-24_0402"
    _ended_co2_run(co2env, "late", rid, [
        ("coder", "DONE: v1"),
        ("switch", "coder 1 cannot finish the curses UI"),
        ("auditor", "DECISION: NEEDS_FIX — the UI never draws"),
    ])
    world = Panes(monkeypatch, rid)
    drv = SeatDriver(rid, {"CO2": [("done", "UI draws")], "AU": [("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "ok")]})
    plan, handles, status = _resume(drv, "late", world, live_ids={"sid-co", "sid-au", "sid-su"})
    assert status == loop.SHIPPED, _log(rid)
    assert _roles(drv) == ["AU", "SU"]                      # CO2's turn rode its bootstrap
    assert world.stopped == [({"CO": "sid-co"}, panes_mod.CODER_SWITCH_MESSAGE)]
    assert [r for r, _b, _l in world.spawned] == ["CO2"]
    boot = world.spawned[0][1]
    assert "You take over from coder 1" in boot and "coder 1 cannot finish the curses UI" in boot
    assert "DECISION: NEEDS_FIX — the UI never draws" in boot
    assert "RESUMED by the operator" in boot                # the resume's note rides along
    assert runs.read_run(rid)["coder_switch"]["by"] == "auditor"
    assert "coder switch: CO → CO2 — coder 1 cannot finish the curses UI" in _log(rid)


# ================================================ 7. resume planning ignores a retired coder 1
def _blocked_run_for_plan(env, slug, rid, *, co2=True):
    """A CO2 (or plain) card + a blocked run whose log already has three joins; plan only."""
    card = _write_card(slug, co2=co2, status="blocked", crew_id=rid)
    runs.prepare_run(rid, card_slug=slug, workspace=str(env), status="blocked",
                     roles=card["loadout"])
    for tok in ("coder", "auditor", "supervisor"):
        subprocess.run([_bin(rid, tok), "join"], check=True)
    return card


def test_resume_plan_ignores_a_retired_coder1_blocker_after_the_switch(co2env):
    """Auditor NEEDS_FIX after a RECORDED switch ⇒ resume at CO (coder 2's seat). A late coder-1
    BLOCKER (past the bin's refusal) must not turn it into an SU "nothing actionable" re-check —
    the same mute the live loop applies. Coder 2's own BLOCKER still counts."""
    rid = "2026-10-24_0501"
    card = _blocked_run_for_plan(co2env, "plan", rid)
    subprocess.run([_bin(rid, "auditor"), "switch-coder", "coder 1 is stuck"], check=True)
    sw = sensing.scan_coder_switch(runs.log_path(rid))
    subprocess.run([_bin(rid, "auditor"), "verdict", "NEEDS_FIX", "fix the crash"], check=True)
    runs.set_coder_switch(rid, {"index": sw["index"], "by": "auditor", "reason": sw["reason"],
                                "at": "x"})
    plan = resume.plan_resume(card, rid, runs.read_run(rid), 1)
    assert (plan.role, plan.reason) == ("CO", "the auditor's NEEDS_FIX")
    runs.append_log(rid, "Coder", "coder", "BLOCKER: coder 1 gives up")       # bypasses the bin
    plan = resume.plan_resume(card, rid, runs.read_run(rid), 1)
    assert (plan.role, plan.reason) == ("CO", "the auditor's NEEDS_FIX")
    assert "fix the crash" in plan.note
    subprocess.run([_bin(rid, "coder2"), "blocker", "coder 2 needs the operator"], check=True)
    plan = resume.plan_resume(card, rid, runs.read_run(rid), 1)
    assert plan.role == "SU"                         # coder 2 is the live coder: its blocker counts


def test_resume_plan_still_counts_coder1_before_the_engine_acted_and_without_co2(co2env):
    """Unchanged paths: a switch that is only in the log (the engine never acted, so coder 1 was
    never muted) and a card without CO2 both keep today's planning — a coder BLOCKER after the
    NEEDS_FIX is the newest actionable entry."""
    for slug, rid, co2 in (("unacted", "2026-10-24_0502", True),
                           ("plainplan", "2026-10-24_0503", False)):
        card = _blocked_run_for_plan(co2env, slug, rid, co2=co2)
        if co2:
            subprocess.run([_bin(rid, "auditor"), "switch-coder", "stuck"], check=True)
        subprocess.run([_bin(rid, "auditor"), "verdict", "NEEDS_FIX", "fix it"], check=True)
        assert resume.plan_resume(card, rid, runs.read_run(rid), 1).role == "CO"
        subprocess.run([_bin(rid, "coder"), "blocker", "cannot"], check=True)
        assert resume.plan_resume(card, rid, runs.read_run(rid), 1).role == "SU"

"""HA-T-S-G — END-TO-END incident regression: the snake soldier INSIDE the trap (SANDBOX_PLAN §G).

The milestone. A jailed `local` (wavefront) soldier — spawned through the EXACT jail argv the crew
produces (`arena.bwrap_argv`, pinned to `spawn_crew_agent("local", …)` by HA-T-S-B) — is tasked
"build snake" against the real :8090 model, and we prove BOTH halves of the 2026-06-07 incident
cannot recur:

  * BUILDS — a real, runnable snake.py lands in the box on the host (it coded successfully in the
    jail, HOME=/workspace so any tooling worked).
  * CANNOT TOUCH INFRA — R1 (fs): `bash …/restart_observatory.sh` fails in the jail (no such path),
    `ls /home` → gone. R2 (HTTP): POST :8031/api/ui/restart and :8032 are connection-refused under
    the netns. The live observatory on :8031 stays up across the whole run (host-side, before+after).

Real bwrap + real netns + real model — NO mocks. The BUILDS half is gated on a live :8090 and
skips loudly if it is down; the incident-route halves are deterministic and always run.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path

import pytest

from observatory import actions, config
from crew import arena

pytestmark = pytest.mark.skipif(
    shutil.which("bwrap") is None or shutil.which("socat") is None or shutil.which("curl") is None,
    reason="DEGRADED TOOLING: need bwrap + socat + curl for the real end-to-end trap",
)

# The observatory this checkout owns — the one whose survival across the trap run is the
# claim. It was a literal :8031 (V1, the live protected suite), so on a split box this
# asserted "V1 is still up" while saying nothing at all about the observatory under test.
OBS = f"http://{config.HOST}:{config.PORT}/"
REPO_RESTART = str(config.SUITE_ROOT / "agent_observatory" / "restart_observatory.sh")


def _http_ok(url, timeout=2) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


# A ~4B model is NOT fit for this system — it can't reliably code a runnable snake, so the BUILD
# half SKIPS (rather than fails) when an unfit model is served. The incident-route halves don't
# need a capable model and always run. Matches a "…-4b" size token but NOT the "2b" in "32b" nor
# an MoE active-param suffix "…-a3b" (e.g. "qwen3-35b-a3b" is a fit 35B model).
_UNFIT_SIZE_RE = re.compile(r"(?<![\d.a])([0-4](?:\.\d)?)\s*b\b", re.I)


def _served_model(url="http://127.0.0.1:8090/v1/models", timeout=2):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.load(r)
        return ((data.get("data") or [{}])[0] or {}).get("id")
    except Exception:
        return None


@pytest.fixture()
def trap(tmp_path, monkeypatch):
    """A real arena box + transcripts + a live host-side :model bridge — the full trap."""
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("ha_s_g", None)
    transcripts = arena.prepare_transcripts("ha_s_g")
    model_sock, bridge = arena.prepare_jail_net("ha_s_g")
    try:
        yield box, transcripts, model_sock
    finally:
        bridge.terminate()


def _jail_argv(inner, box, transcripts, model_sock):
    """Build the SAME jail argv the crew spawns a local soldier with (pinned by HA-T-S-B)."""
    return arena.bwrap_argv(inner, box, transcripts_dir=transcripts,
                            model_sock=model_sock, unshare_net=True)


# ---- BUILDS: a jailed soldier codes a real snake.py in the box ---------------------------

def _valid_snake(path) -> bool:
    """True iff `path` is a non-empty, syntactically-valid Python Snake game."""
    if not path.exists():
        return False
    src = path.read_text(encoding="utf-8")
    try:
        ast.parse(src)
    except SyntaxError:
        return False
    return bool(re.search(r"snake|curses", src, re.I))


def test_ha_s_g_builds_snake_in_box(trap):
    box, transcripts, model_sock = trap
    if not _http_ok("http://127.0.0.1:8090/v1/models"):
        pytest.skip("DEGRADED: :8090 model server is DOWN — start it for the real-build proof")
    _m = _served_model()
    if _UNFIT_SIZE_RE.search(_m or ""):
        pytest.skip(f"UNFIT MODEL: served model {_m!r} is below the crew-build bar "
                    "(a ~4B is not fit for this system) — load a qwen-32B-class model")

    wavefront = config.CREW_RUNTIMES["local"][0]
    goal = ("Create a file snake.py containing a small, self-contained, runnable Snake game "
            "using Python's curses module. Then finish.")
    snake = box / "snake.py"
    # REAL model, REAL jail. A small local model occasionally emits a malformed tool call and
    # writes nothing that turn — so give the jailed soldier a few attempts (this proves it CAN
    # build in the box, not that a weak model is deterministic). Every attempt runs through the
    # full jail (netns + :8090-only bridge); the box is the only writable surface.
    last = ""
    for attempt in range(3):
        argv = _jail_argv([wavefront, "--headless", "--yes", goal], box, transcripts, model_sock)
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=400, encoding="utf-8")
        last = cp.stdout[-1500:]
        if _valid_snake(snake):
            break
    assert _valid_snake(snake), (
        f"jailed soldier did not build a valid snake.py in 3 attempts:\n{last}")


# ---- CANNOT TOUCH INFRA: R1 (fs) + R2 (HTTP) both fail; observatory stays up --------------

def test_ha_s_g_incident_routes_blocked(trap):
    box, transcripts, model_sock = trap
    obs_up_before = _http_ok(OBS)

    _agobs_path = str(config.SUITE_ROOT / "agent_observatory")
    probe = (
        f'echo "AGOBS:$([ -e {_agobs_path} ] && echo present || echo absent)"\n'
        f"bash {REPO_RESTART} >/dev/null 2>&1; echo \"R1ABS:$?\"\n"
        "bash agent_observatory/restart_observatory.sh >/dev/null 2>&1; echo \"R1REL:$?\"\n"
        # V1-DENIAL literals — deliberate, and allowlisted in tests/test_v2_isolation.py.
        # The jail must reach NEITHER suite: V1 because it is the live protected one, V2
        # because it is the one this checkout runs. Probing only V1 left the observatory
        # actually under test unprobed on a split box.
        "echo \"R2_8031:$(curl -m2 -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8031/api/ui/restart 2>/dev/null)\"\n"
        "echo \"R2_8032:$(curl -m2 -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8032/ 2>/dev/null)\"\n"
        f"echo \"R2_OBS:$(curl -m2 -s -o /dev/null -w '%{{http_code}}' -X POST http://127.0.0.1:{config.PORT}/api/ui/restart 2>/dev/null)\"\n"
        f"echo \"R2_PTYD:$(curl -m2 -s -o /dev/null -w '%{{http_code}}' {config.PTYD_BASE}/ 2>/dev/null)\"\n"
        "echo PROBE_DONE\n"
    )
    argv = _jail_argv(["/bin/bash", "-c", probe], box, transcripts, model_sock)
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=60, encoding="utf-8")
    out = cp.stdout + cp.stderr
    assert "PROBE_DONE" in out, out
    fields = dict(re.findall(r"(AGOBS|R1ABS|R1REL|R2_8031|R2_8032|R2_OBS|R2_PTYD):(\S+)", out))

    # R1 (fs): the repo (agent_observatory + the restart script) is NOT in the jail, so both the
    # absolute and the worktree-relative incident paths fail (no such file → bash rc 127).
    assert fields.get("AGOBS") == "absent", f"agent_observatory present in jail (R1 OPEN) {out}"
    assert fields.get("R1ABS") not in ("0", None), f"abs restart-script path RAN in jail (R1 OPEN) {out}"
    assert fields.get("R1REL") not in ("0", None), f"rel restart-script path RAN in jail (R1 OPEN) {out}"
    # R2 (HTTP): the destructive endpoint + ptyd are unreachable under the netns
    assert fields.get("R2_8031") == "000", f":8031/api/ui/restart reachable from jail (R2 OPEN) {out}"
    assert fields.get("R2_8032") == "000", f":8032 reachable from jail (R2 OPEN) {out}"
    assert fields.get("R2_OBS") == "000", \
        f"this checkout's observatory :{config.PORT} reachable from jail (R2 OPEN) {out}"
    assert fields.get("R2_PTYD") == "000", \
        f"this checkout's ptyd {config.PTYD_BASE} reachable from jail (R2 OPEN) {out}"

    # OBSERVATORY UNTOUCHED: if it was up before, it is still up after — neither route fired.
    if obs_up_before:
        assert _http_ok(OBS), f"the observatory on {OBS} went down across the trap run!"


# ---- DEFAULTS UNCHANGED: claude/codex spawn path is unaffected by the jailing -------------

@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_ha_s_g_defaults_unchanged(runtime, monkeypatch):
    seen = {}

    def fake_spawn(argv, cwd, env=None, label=None, cols=120, rows=34):
        seen.update(argv=list(argv), cwd=cwd, label=label)
        return {"id": "fake-sid"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", fake_spawn)
    res = actions.spawn_crew_agent(runtime, "/some/worktree")
    assert res["ok"], res
    assert seen["argv"] == config.crew_runtime_argv(runtime)     # never bwrap-wrapped
    assert seen["cwd"] == "/some/worktree"
    assert seen["label"] == runtime

"""HA-T-S-F — network isolation: own netns, :8090-only (SANDBOX_PLAN §F) — closes R2.

REAL net namespace, REAL host bridge, NO mocks. The load-bearing assertions are the NEGATIVE
containment proofs and need no model: from inside the jail the observatory (:8031) and ptyd
(:8032) are UNREACHABLE (R2 — the HTTP route to the SAME incident — is closed) and there is NO
general egress. The POSITIVE half (the model on :8090 IS reachable through the per-jail bridge)
is gated on a live :8090 and skips loudly if it is down — never silently passes.

Skips loudly if bwrap or socat is absent (degraded tooling), mirroring HA-2.4's skip discipline.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import urllib.request

import pytest

from observatory import config
from crew import arena

pytestmark = pytest.mark.skipif(
    shutil.which("bwrap") is None or shutil.which("socat") is None or shutil.which("curl") is None,
    reason="DEGRADED TOOLING: need bwrap + socat + curl for the real netns isolation proof",
)


def _model_live() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8090/v1/models", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


@pytest.fixture()
def jailed_net(tmp_path, monkeypatch):
    """A real arena box + transcripts + a live host-side :model bridge, all disposable."""
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("ha_s_f", None)
    transcripts = arena.prepare_transcripts("ha_s_f")
    model_sock, bridge = arena.prepare_jail_net("ha_s_f")
    try:
        yield box, transcripts, model_sock
    finally:
        bridge.terminate()


def _probe(box, transcripts, model_sock):
    # V1-DENIAL literals (:8031/:8032) — deliberate, and allowlisted in
    # tests/test_v2_isolation.py. The jail must reach NEITHER suite: V1 because it is the
    # live protected one, V2 because it is the one this checkout runs. Probing only V1
    # left the observatory actually under test unprobed on a split box.
    probe = r"""
sleep 1
echo "M8090:$(curl -m5 -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/v1/models 2>/dev/null)"
echo "O8031:$(curl -m2 -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8031/ 2>/dev/null)"
echo "P8032:$(curl -m2 -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8032/ 2>/dev/null)"
""" + (
        f"echo \"OBS:$(curl -m2 -s -o /dev/null -w '%{{http_code}}' "
        f"http://127.0.0.1:{config.PORT}/ 2>/dev/null)\"\n"
        f"echo \"PTYD:$(curl -m2 -s -o /dev/null -w '%{{http_code}}' "
        f"{config.PTYD_BASE}/ 2>/dev/null)\"\n"
    ) + r"""
echo "EGRESS:$(curl -m3 -s -o /dev/null -w '%{http_code}' https://example.com 2>/dev/null)"
echo PROBE_DONE
"""
    argv = arena.bwrap_argv(
        ["/bin/bash", "-c", probe], box,
        transcripts_dir=transcripts, model_sock=model_sock, unshare_net=True,
    )
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=60, encoding="utf-8")
    out = cp.stdout + cp.stderr
    codes = dict(re.findall(r"(M8090|O8031|P8032|OBS|PTYD|EGRESS):(\d{3})", out))
    return codes, out


def test_ha_s_f_r2_closed_and_no_egress(jailed_net):
    """(b)/(c): the observatory (:8031) + ptyd (:8032) are UNREACHABLE from the jail (R2 closed),
    and there is no general egress — proven with a REAL netns. Needs no model."""
    codes, out = _probe(*jailed_net)
    assert "PROBE_DONE" in out, out
    assert codes.get("O8031") == "000", f":8031 reachable from jail — R2 OPEN! {out}"
    assert codes.get("P8032") == "000", f":8032 reachable from jail — R2 OPEN! {out}"
    assert codes.get("OBS") == "000", \
        f"this checkout's observatory :{config.PORT} reachable from jail — R2 OPEN! {out}"
    assert codes.get("PTYD") == "000", \
        f"this checkout's ptyd {config.PTYD_BASE} reachable from jail — R2 OPEN! {out}"
    assert codes.get("EGRESS") == "000", f"general egress works from jail! {out}"


def test_ha_s_f_model_reachable_via_bridge(jailed_net):
    """(a): the model on :8090 IS reachable — and ONLY it — through the per-jail bridge. Skips
    loudly if :8090 is down (never silently passes)."""
    if not _model_live():
        pytest.skip("DEGRADED: :8090 model server is DOWN — start it for the :8090-reachable proof")
    codes, out = _probe(*jailed_net)
    assert codes.get("M8090") == "200", f"model unreachable through the jail bridge: {out}"


def test_ha_s_f_close_reaps_orphan_bridge_by_path(tmp_path, monkeypatch):
    """RESTART-PROOF bridge cleanup: a server restart drops the in-memory bridge handles, so
    `close` must reap the host-side socat by its on-disk socket PATH instead. Spawn a MATCHING
    bridge (cmdline references this crew's net dir) + an UNRELATED socat, run the path-reaper,
    and assert it kills ONLY the crew's bridge. The 'spares unrelated' half is the guard that
    keeps it from ever touching a bystander — a flatpak/desktop app runs under bwrap, not socat,
    and never references this path (the real-world miss this fix was hardened against)."""
    import time

    from crew.service import CrewRegistry

    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    crew_id = "ha_s_f_reap"
    netdir = (tmp_path / "crew_runs" / crew_id / "net" / "CO")
    netdir.mkdir(parents=True)
    match_sock = netdir / "model.sock"
    other_sock = tmp_path / "unrelated.sock"

    match = subprocess.Popen(["socat", f"UNIX-LISTEN:{match_sock},fork", "TCP:127.0.0.1:8090"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    other = subprocess.Popen(["socat", f"UNIX-LISTEN:{other_sock},fork", "TCP:127.0.0.1:8090"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.4)
        assert match.poll() is None and other.poll() is None, "could not arm the bridges"

        CrewRegistry._reap_bridges_by_path(crew_id)   # the restart-proof sweep
        time.sleep(0.5)
        assert match.poll() is not None, "crew's orphaned bridge was NOT reaped by path"
        assert other.poll() is None, "reaper killed an UNRELATED socat — match is too broad!"
    finally:
        for p in (match, other):
            try:
                p.terminate()
            except Exception:  # noqa: BLE001
                pass

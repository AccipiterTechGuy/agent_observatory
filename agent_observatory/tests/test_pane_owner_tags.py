"""Owner tags from a pane's own environment → the Terminal page's header badge (2026-11-11).

Space Hub is the first producer ("Space Hub 01"), but the observatory side knows no producer:
it reads `PANE_BADGE_*` from the pane's root process and fills the same flow-owner
fields the Crew Train fills. A Crew Train pane keeps its Train badge.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from observatory import pane_owner_tags as pot
from test_train_pane_badge import _install_terminal_fakes, _pane, _terminal_rows

TAGS = {"PANE_BADGE_OWNER": "Space Hub", "PANE_BADGE_ROLE": "01",
        "PANE_BADGE_RUN": "2026-11-11_0003",
        "PANE_BADGE_DETAIL": "DEFAULT_01 · CODER",
        "PANE_BADGE_POS": "1", "PANE_BADGE_TOTAL": "7"}


@pytest.fixture(autouse=True)
def _fresh_cache():
    pot.reset_cache()
    yield
    pot.reset_cache()


@pytest.fixture
def tagged_process():
    """A real child process born with the tags in its environment, like a ptyd pane."""
    env = dict(os.environ)
    env.update(TAGS)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=env)
    time.sleep(0.2)
    yield proc
    proc.kill()
    proc.wait()


def test_parse_needs_owner_and_role_and_reads_numbers():
    assert pot.parse({}) is None
    assert pot.parse({"PANE_BADGE_OWNER": "Space Hub"}) is None
    assert pot.parse({"PANE_BADGE_ROLE": "01"}) is None
    got = pot.parse(TAGS)
    assert got == {"owner": "Space Hub", "role": "01", "run": "2026-11-11_0003",
                   "detail": "DEFAULT_01 · CODER", "pos": 1, "total": 7}
    odd = pot.parse({"PANE_BADGE_OWNER": "  Space \n Hub ", "PANE_BADGE_ROLE": "SU",
                     "PANE_BADGE_POS": "x"})
    assert odd["owner"] == "Space Hub" and odd["pos"] is None and odd["total"] is None


def test_tags_are_read_from_a_real_process_environment(tagged_process):
    assert pot.tags_for(tagged_process.pid)["owner"] == "Space Hub"
    assert pot.tags_for(str(tagged_process.pid))["role"] == "01"      # ptyd sends ints or str


def test_untagged_gone_or_bad_pids_have_no_tags():
    untagged = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                env={k: v for k, v in os.environ.items()
                                     if not k.startswith(pot.PREFIX)})
    try:
        time.sleep(0.2)
        assert pot.tags_for(untagged.pid) is None
    finally:
        untagged.kill()
        untagged.wait()
    assert pot.tags_for(untagged.pid) is None                         # gone
    for bad in (None, "", "x", 0, -5):
        assert pot.tags_for(bad) is None


def test_terminal_rows_badge_a_tagged_pane_and_the_train_still_wins(monkeypatch, tagged_process):
    hub = dict(_pane("hub-pane"), pid=tagged_process.pid)
    train = dict(_pane("train-pane"), pid=tagged_process.pid)        # tagged AND a train pane
    plain = _pane("plain-pane")
    pane_live = _install_terminal_fakes(
        monkeypatch, [hub, train, plain],
        train_map={"train-pane": {"run_id": "2026-08-16_0106", "card_slug": "card-x",
                                   "status": "running", "role": "CO", "pos": 1, "total": 3}})
    rows = {row["pane_id"]: row for row in _terminal_rows(pane_live)}

    assert {k: rows["hub-pane"][k] for k in (
        "train_owner", "train_role", "train_pos", "train_total", "train_run_id", "train_card"
    )} == {"train_owner": "Space Hub", "train_role": "01", "train_pos": 1, "train_total": 7,
           "train_run_id": "2026-11-11_0003", "train_card": "DEFAULT_01 · CODER"}
    assert rows["train-pane"]["train_owner"] == "Train 1"
    assert rows["train-pane"]["train_role"] == "CO"
    assert rows["plain-pane"]["train_owner"] is None


def test_the_tag_prefix_survives_ptyd_environment_scrubbing():
    """ptyd drops its suite-service prefixes from every new pane's env. A tag under one of
    them never reaches the pane — the first version used OBSERVATORY_ and every badge was
    empty on the live page while every fake-daemon test passed. Read ptyd's own list."""
    import ast
    from pathlib import Path
    daemon = Path(__file__).resolve().parents[2] / "pty_terminal" / "ptyd" / "daemon.py"
    tree = ast.parse(daemon.read_text(encoding="utf-8"))
    prefixes = keys = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id == "_SERVICE_ENV_PREFIXES":
                prefixes = ast.literal_eval(node.value)
            if node.targets[0].id == "_SERVICE_ENV_KEYS":
                keys = {e.value for e in node.value.args[0].elts}
    assert prefixes and keys is not None, "ptyd's scrub lists moved — re-point this guard"
    for name in TAGS:
        assert not name.startswith(prefixes), f"ptyd would strip {name}"
        assert name not in keys, f"ptyd would strip {name}"

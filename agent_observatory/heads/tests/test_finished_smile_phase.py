"""The head smiles when an agent finishes a task: the observatory's visual_state "finished"
(a turn that did real work just settled, held 12 s) reaches the avatar as phase "finished".

It used to fall through PHASE_MAP to "idle", so the avatar's finished look never showed.

    cd agent_observatory && /usr/bin/python3 -m pytest -q -c /dev/null --rootdir . heads/tests/test_finished_smile_phase.py
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from heads.controller import PHASE_MAP, Lane   # noqa: E402


def test_finished_reaches_the_avatar_as_finished():
    lane = Lane("cli")
    lane.agent_phase = "finished"
    assert lane.phase() == "finished"


def test_talking_still_wins_over_finished():
    lane = Lane("cli")
    lane.agent_phase = "finished"
    lane.voice_phase = "talking"           # a speaking mouth never smiles
    assert lane.phase() == "talking"


def test_finished_is_not_busy_and_the_old_phases_are_unchanged():
    assert PHASE_MAP["finished"] == "finished"
    assert PHASE_MAP["finished"] not in ("working", "thinking", "talking")   # lane_busy stays False
    for k, v in {"idle": "idle", "working": "working", "thinking": "thinking",
                 "long_idle": "sleeping", "waiting": "thinking", "asking": "thinking",
                 "running": "working", "busy": "working", "done": "idle",
                 "sleeping": "sleeping", "talking": "talking"}.items():
        assert PHASE_MAP[k] == v, k
    lane = Lane("cli")
    lane.agent_phase = "exited"            # anything unknown still reads idle
    assert lane.phase() == "idle"

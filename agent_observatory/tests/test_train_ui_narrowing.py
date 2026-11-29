"""static/train/loadout.js — the LOADOUT reasoning-selector narrowing (codex efforts_by_model).

The board's modules are DOM-bound (they cannot run outside a page), so we verify the change two
ways without a browser: (1) `node --check` proves the board parses; (2) a node harness re-executes
the EXACT narrowing rule the editor uses (`agentEfforts`). The MECHANISM (a codex model
narrows REASONING to its own efforts_by_model entry; `auto` falls back to the flat union) is
proven against SYNTHETIC data, since the real committed config is periodically live-
recalibrated as codex models change upstream and can legitimately narrow every model to
identical tiers — a second test checks the invariants that still hold against whatever the
real config says today. Skipped if node is unavailable.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_TRAIN_JS = _ROOT / "static" / "train.js"
_CONFIG = _ROOT / "train" / "agent_config.json"

requires_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


@requires_node
def test_train_js_parses():
    # as modules on stdin: on Node 24 `node --check file.js` passes any file with import/export
    for path in [_TRAIN_JS, *sorted((_ROOT / "static" / "train").glob("*.js"))]:
        out = subprocess.run(["node", "--input-type=module", "--check"], input=path.read_text(encoding="utf-8"),
                             capture_output=True, text=True, encoding="utf-8")
        assert out.returncode == 0, (path.name, out.stderr)


# The verbatim narrowing rule from train/loadout.js `agentEfforts` — kept in sync with the shipped
# function (3 lines). If loadout.js changes the rule, this harness must change with it.
_HARNESS = r"""
const fs = require('fs');
const cfg = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));
const AUTO = cfg.auto || 'auto';
function agentCfg(agent){ return (cfg.agents || {})[agent] || {}; }
function agentOpts(agent, key){ const v = agentCfg(agent)[key]; return Array.isArray(v) ? v : []; }
function agentEfforts(agent, model){
  const ebm = agentCfg(agent).efforts_by_model;
  if (ebm && model && model !== AUTO && Array.isArray(ebm[model])) return ebm[model];
  return agentOpts(agent, 'efforts');
}
const out = {
  sol:   agentEfforts('codex', 'gpt-5.6-sol'),
  five5: agentEfforts('codex', 'gpt-5.5'),
  auto:  agentEfforts('codex', AUTO),
  claude_opus: agentEfforts('claude', 'opus'),  // no map -> flat efforts
};
process.stdout.write(JSON.stringify(out));
"""


def _run_harness(config_path):
    out = subprocess.run(["node", "-e", _HARNESS, str(config_path)],
                         capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@requires_node
def test_agent_efforts_narrows_per_model_on_a_synthetic_config(tmp_path):
    # The MECHANISM (a codex model narrows to its own efforts_by_model entry; a model absent
    # from the map, or `auto`, falls back to the flat union) proven against SYNTHETIC data —
    # not the real committed config, which is periodically live-recalibrated as codex models
    # change upstream and can legitimately narrow every model to the same tiers (in which case
    # the real config alone can no longer show a per-model DIFFERENCE to assert against).
    cfg = {
        "auto": "auto",
        "agents": {
            "codex": {
                "efforts": ["low", "medium", "high", "xhigh"],
                "efforts_by_model": {
                    "gpt-5.6-sol": ["low", "medium", "high", "xhigh", "ultra"],
                    "gpt-5.5": ["low", "medium", "high", "xhigh"],
                },
            },
            "claude": {"efforts": ["low", "medium", "high", "xhigh", "max"]},
        },
    }
    config_path = tmp_path / "agent_config.json"
    config_path.write_text(json.dumps(cfg), encoding="utf-8")
    res = _run_harness(config_path)
    # a codex model narrows to ITS efforts
    assert "ultra" in res["sol"]                    # sol offers ultra
    assert "ultra" not in res["five5"]              # gpt-5.5 does NOT
    assert res["five5"] == ["low", "medium", "high", "xhigh"]
    # model auto -> the flat union (the per-model map is never consulted for auto)
    assert res["auto"] == ["low", "medium", "high", "xhigh"]
    # claude has no efforts_by_model -> flat efforts, unchanged behaviour
    # claude carries NO efforts_by_model, so any model falls back to its flat list — whatever the
    # last calibration read. Asserted against the committed file rather than a frozen literal: the
    # invariant is "flat, not per-model", and hard-coding the tiers made this fail the day claude
    # shipped `ultracode` (2026-07-28), which is a catalog change, not a narrowing bug.
    claude = (cfg.get("agents") or {}).get("claude") or {}
    assert res["claude_opus"] == claude.get("efforts")
    assert not claude.get("efforts_by_model"), "claude is the flat-efforts case this test exists for"


@requires_node
def test_agent_efforts_against_the_real_committed_config():
    # The invariants that hold regardless of today's live calibration: every codex model named
    # in `models` has an efforts_by_model entry, `auto` always falls back to the flat union
    # (never a per-model list), and claude (no efforts_by_model at all) stays flat.
    res = _run_harness(_CONFIG)
    cfg = json.loads(_CONFIG.read_text(encoding="utf-8"))
    codex = (cfg.get("agents") or {}).get("codex") or {}
    assert set(codex.get("models") or []) <= set((codex.get("efforts_by_model") or {}).keys())
    assert res["auto"] == codex.get("efforts")
    # claude carries NO efforts_by_model, so any model falls back to its flat list — whatever the
    # last calibration read. Asserted against the committed file rather than a frozen literal: the
    # invariant is "flat, not per-model", and hard-coding the tiers made this fail the day claude
    # shipped `ultracode` (2026-07-28), which is a catalog change, not a narrowing bug.
    claude = (cfg.get("agents") or {}).get("claude") or {}
    assert res["claude_opus"] == claude.get("efforts")
    assert not claude.get("efforts_by_model"), "claude is the flat-efforts case this test exists for"

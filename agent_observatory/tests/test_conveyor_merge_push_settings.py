"""conveyor_engine T5 — Merge on pass / Push on merge: the split of the old combined
``crew_train.supervisor_merges`` toggle into two Settings-page switches.

Covers: default OFF for both new keys · env override doors · ``push_effective`` gating
(push is inert unless merge is ON) · migration of the legacy ``supervisor_merges`` key ·
the SU briefing summary line per state · the ``/api/train/settings`` GET/POST round-trip.
"""
from __future__ import annotations

import importlib

import pytest
import yaml
from starlette.testclient import TestClient

from conveyor_engine import briefings, settings


@pytest.fixture
def yaml_path(tmp_path, monkeypatch):
    path = tmp_path / "operator_settings.yaml"
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    for k in ("OBSERVATORY_TRAIN_MERGE_ON_PASS", "OBSERVATORY_TRAIN_PUSH_ON_MERGE",
              "OBSERVATORY_TRAIN_SUPERVISOR_MERGES"):
        monkeypatch.delenv(k, raising=False)
    import operator_settings.store as op_store
    importlib.reload(op_store)
    return path


def _write_crew_train_block(path, block: dict) -> None:
    path.write_text(yaml.safe_dump({"crew_train": block}), encoding="utf-8")


# ============================================================== default OFF
def test_both_flags_default_off(yaml_path):
    assert settings.merge_on_pass_enabled() is False
    assert settings.push_on_merge_enabled() is False
    assert settings.push_effective() is False


# ==================================================== push inert unless merge ON
def test_push_effective_is_off_when_merge_off_even_if_push_key_is_on(yaml_path):
    _write_crew_train_block(yaml_path, {"merge_on_pass": False, "push_on_merge": True})
    assert settings.merge_on_pass_enabled() is False
    assert settings.push_on_merge_enabled() is True
    assert settings.push_effective() is False              # gated — meaningless without merge


def test_push_effective_is_on_when_both_keys_are_on(yaml_path):
    _write_crew_train_block(yaml_path, {"merge_on_pass": True, "push_on_merge": True})
    assert settings.push_effective() is True


def test_merge_on_push_off_is_the_local_only_state(yaml_path):
    _write_crew_train_block(yaml_path, {"merge_on_pass": True, "push_on_merge": False})
    assert settings.merge_on_pass_enabled() is True
    assert settings.push_effective() is False


# ============================================================ env override doors
def test_env_override_merge_on_pass(yaml_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_MERGE_ON_PASS", "1")
    assert settings.merge_on_pass_enabled() is True
    monkeypatch.setenv("OBSERVATORY_TRAIN_MERGE_ON_PASS", "0")
    assert settings.merge_on_pass_enabled() is False


def test_env_override_push_on_merge(yaml_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_PUSH_ON_MERGE", "1")
    assert settings.push_on_merge_enabled() is True
    monkeypatch.setenv("OBSERVATORY_TRAIN_PUSH_ON_MERGE", "0")
    assert settings.push_on_merge_enabled() is False


# ==================================================================== migration
def test_legacy_supervisor_merges_on_migrates_to_both_effective(yaml_path):
    _write_crew_train_block(yaml_path, {"supervisor_merges": True})
    assert settings.merge_on_pass_enabled() is True
    assert settings.push_on_merge_enabled() is True
    assert settings.push_effective() is True


def test_legacy_supervisor_merges_off_migrates_to_both_off(yaml_path):
    _write_crew_train_block(yaml_path, {"supervisor_merges": False})
    assert settings.merge_on_pass_enabled() is False
    assert settings.push_on_merge_enabled() is False


def test_new_keys_present_override_the_legacy_key(yaml_path):
    """An explicit new-key value wins even if the legacy key disagrees (T5's Settings UI is
    now the source of truth once the operator has saved through it)."""
    _write_crew_train_block(yaml_path, {"supervisor_merges": True,
                                        "merge_on_pass": False, "push_on_merge": False})
    assert settings.merge_on_pass_enabled() is False
    assert settings.push_on_merge_enabled() is False


def test_supervisor_merges_enabled_alias_still_reads_the_legacy_key(yaml_path):
    _write_crew_train_block(yaml_path, {"supervisor_merges": True})
    assert settings.supervisor_merges_enabled() is True


# =========================================================== writer round-trips + byte-preserve
def test_set_merge_on_pass_persists_and_preserves_other_keys(yaml_path):
    yaml_path.write_text(yaml.safe_dump({"crew_train": {"autofeed": True},
                                         "unrelated": {"x": 1}}), encoding="utf-8")
    assert settings.set_merge_on_pass_enabled(True) is True
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert raw["crew_train"]["merge_on_pass"] is True
    assert raw["crew_train"]["autofeed"] is True           # untouched
    assert raw["unrelated"] == {"x": 1}                    # untouched


def test_set_push_on_merge_persists(yaml_path):
    assert settings.set_push_on_merge_enabled(True) is True
    assert settings.push_on_merge_enabled() is True


# ==================================================================== briefing summary line
def test_merge_summary_line_both_off():
    line = settings.merge_summary_line(False, False)
    assert "merge toggle = OFF" in line
    assert "BRANCH-READY" in line


def test_merge_summary_line_merge_on_push_off():
    line = settings.merge_summary_line(True, False)
    assert "merge toggle = ON" in line
    assert "do NOT push" in line
    assert "LOCALLY" in line


def test_merge_summary_line_both_on():
    line = settings.merge_summary_line(True, True)
    assert "merge toggle = ON" in line
    assert "push origin master" in line
    assert "pushed <hash>" in line


def test_su_briefing_banner_reflects_merge_only_state(yaml_path, tmp_path):
    from conveyor_engine.loop import RunContext

    card = {"slug": "mergepush", "title": "mergepush", "spec": "do the thing"}
    ctx = RunContext(run_id="2026-07-06_9001", run_dir=str(tmp_path / "rd"),
                     workspace=str(tmp_path / "wt"), branch="train/2026-07-06_9001", base="master")
    md = briefings.render_su_briefing(card, ctx, merge_enabled=True, push_enabled=False)
    assert "do NOT push" in md
    md_both = briefings.render_su_briefing(card, ctx, merge_enabled=True, push_enabled=True)
    assert "push origin master" in md_both
    md_off = briefings.render_su_briefing(card, ctx, merge_enabled=False, push_enabled=False)
    assert "BRANCH-READY" in md_off


# ================================================================ API GET/POST round-trip
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "operator_settings.yaml"))
    for k in ("OBSERVATORY_TRAIN_MERGE_ON_PASS", "OBSERVATORY_TRAIN_PUSH_ON_MERGE"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    import app as appmod
    return TestClient(appmod.app)


def test_merge_push_settings_default_off_and_round_trip(client):
    r = client.get("/api/train/settings")
    assert r.status_code == 200
    body = r.json()
    assert body["merge_on_pass"] is False
    assert body["push_on_merge"] is False

    r2 = client.post("/api/train/settings", json={"merge_on_pass": True})
    assert r2.status_code == 200
    assert r2.json()["merge_on_pass"] is True

    r3 = client.get("/api/train/settings")
    assert r3.json()["merge_on_pass"] is True
    assert r3.json()["push_on_merge"] is False             # untouched by the merge-only save

    r4 = client.post("/api/train/settings", json={"push_on_merge": True})
    assert r4.status_code == 200
    assert r4.json()["push_on_merge"] is True

    r5 = client.get("/api/train/settings")
    assert r5.json()["merge_on_pass"] is True
    assert r5.json()["push_on_merge"] is True


def test_settings_post_rejects_empty_body(client):
    r = client.post("/api/train/settings", json={})
    assert r.status_code == 400


def test_normalized_settings_save_preserves_crew_train_block(yaml_path, monkeypatch):
    """PROVEN LIVE 2026-07-17: a loop_engine Settings save rewrote operator_settings.yaml
    from the normalizer-known blocks only, silently DELETING crew_train — every train
    toggle (autofeed/merge/push/autoclose) reverted to OFF and the conveyor went idle.
    A normalized save must preserve top-level keys it does not own."""
    import operator_settings.store as op_store

    settings.set_autofeed_enabled(True)                      # the conveyor's raw-merge writer
    assert settings.autofeed_enabled() is True

    block = dict(op_store.effective_loop_engine())
    revision = block.pop("revision")
    op_store.save_loop_engine(block, revision)               # the normalized writer that wiped it

    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert raw.get("crew_train", {}).get("autofeed") is True, \
        "normalized settings save deleted the crew_train block"
    assert settings.autofeed_enabled() is True


# ============================================ landing branch = the repo's checked-out branch
def test_su_briefing_lands_on_the_checked_out_branch_not_master(yaml_path, tmp_path):
    """2026-10-06: a repo with no ``master`` whose checkout sits on an operator branch. The SU
    must be told to merge/push THAT branch, in both the summary and the action lines."""
    import subprocess
    from conveyor_engine.loop import RunContext

    repo = tmp_path / "repo"
    repo.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    g("init", "-q", "-b", "main")
    g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "c0")
    g("checkout", "-q", "-b", "port/op-branch")
    assert briefings.landing_branch(str(repo)) == "port/op-branch"
    card = {"slug": "landing", "title": "landing", "spec": "do the thing"}
    ctx = RunContext(run_id="2026-10-06_9001", run_dir=str(tmp_path / "rd"),
                     workspace=str(tmp_path / "wt"), branch="train/2026-10-06_9001", base="HEAD",
                     repo_root=str(repo))
    md = briefings.render_su_briefing(card, ctx, merge_enabled=True, push_enabled=True)
    assert "git push origin port/op-branch" in md
    assert "into port/op-branch" in md
    assert "origin master" not in md and "into master" not in md
    assert "origin main" not in md


def test_landing_branch_without_repo_keeps_master():
    assert briefings.landing_branch("") == "master"


# ====================== SET-02: the Settings page never shows Push differently from the server
# The real settings.js switch functions run in node against a fake /api/train/settings whose
# saves the script applies and answers in any order (and can fail, or fail halfway).
_MERGE_PUSH_HARNESS = r"""
const src = require('fs').readFileSync(process.argv[1], 'utf8');
function grab(re, name) { const m = src.match(re); if (!m) throw new Error(name + ' not found'); return m[0]; }
const fn = (name) => grab(new RegExp('\\n  function ' + name + '\\([^)]*\\) \\{[\\s\\S]*?\\n  \\}'), name);
const code = [grab(/\n  var ctdMpGen = 0, ctdMpInflight = 0;/, 'ctdMpGen'),
  ...['ctdUpdateMergePushState', 'ctdSyncMergePush', 'ctdSaveMergePush', 'ctdWireMergePush'].map(fn)].join('\n');

function box() { return { checked: false, disabled: false, ls: [], addEventListener(t, f) { if (t === 'change') this.ls.push(f); } }; }
function pill() { const o = { textContent: '', cls: new Set() }; o.classList = { toggle(c, on) { o.cls[on ? 'add' : 'delete'](c); } }; return o; }
const reply = (status, body) => ({ ok: status === 200, status, json: () => Promise.resolve(body) });

function page(state) {
  const srv = { state, hold: false, pending: [], getFails: false, halfFailNext: false, holdGets: false, gets: [] };
  const els = { 'ctd-merge-on-pass': box(), 'ctd-push-on-merge': box(),
                'ctd-merge-on-pass-readout': pill(), 'ctd-push-on-merge-readout': pill() };
  const status = [];
  const fetch = (url, opts) => {
    if (!(opts && opts.method === 'POST')) {   // read now, delivered now or when held reads are let go
      const r = srv.getFails ? reply(500, { ok: false, error: 'boom' })
                             : reply(200, Object.assign({ ok: true }, srv.state));
      if (!srv.holdGets) return Promise.resolve(r);
      return new Promise((res) => srv.gets.push(() => res(r)));
    }
    const body = JSON.parse(opts.body);
    const half = srv.halfFailNext; srv.halfFailNext = false;
    let resolve; const answered = new Promise((r) => { resolve = r; });
    const job = {
      body,
      apply() {   // the server writes the keys one by one, as api/train.py does
        for (const k of ['merge_on_pass', 'push_on_merge']) {
          if (!(k in body)) continue;
          if (half && k === 'push_on_merge') { job.failed = true; return; }
          srv.state[k] = !!body[k];
        }
      },
      answer() { resolve(job.failed ? reply(500, { ok: false, error: 'save failed' })
                                    : reply(200, Object.assign({ ok: true }, body))); },
    };
    if (srv.hold) srv.pending.push(job); else { job.apply(); job.answer(); }
    return answered;
  };
  const wire = new Function('el', 'fetch', 'ctdSetStatus', code + '\nreturn ctdWireMergePush;')(
    (id) => els[id] || null, fetch, (t) => status.push(t));
  return { srv, els, status, wire };
}
const flush = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0)); };
function click(p, id) {
  const b = p.els[id];
  if (b.disabled) throw new Error('clicked a disabled box: ' + id);
  b.checked = !b.checked; b.ls.forEach((f) => f());
}
const MERGE = 'ctd-merge-on-pass', PUSH = 'ctd-push-on-merge';
function look(p, step) {
  const m = p.srv.state.merge_on_pass, u = p.srv.state.push_on_merge;
  const seen = { merge_box: p.els[MERGE].checked, push_box: p.els[PUSH].checked,
                 push_disabled: p.els[PUSH].disabled,
                 merge_readout: p.els[MERGE + '-readout'].textContent,
                 push_readout: p.els[PUSH + '-readout'].textContent };
  const want = { merge_box: m, push_box: u, push_disabled: !m && !u,
                 merge_readout: m ? 'on' : 'off',
                 push_readout: m ? (u ? 'on' : 'off') : (u ? 'on once Merge is on' : 'needs Merge on') };
  const wrong = Object.keys(want).filter((k) => seen[k] !== want[k]);
  return { step, server: Object.assign({}, p.srv.state), seen, wrong };
}
async function scenario(state, steps) {
  const p = page(state); const out = [];
  for (const [name, act] of steps) { await act(p); await flush(); out.push(look(p, name)); }
  return { steps: out, status: p.status };
}
const load = ['load', async (p) => { p.wire(); }];
(async () => {
  const R = {};
  R.page_path = await scenario({ merge_on_pass: true, push_on_merge: true }, [load,
    ['merge off', (p) => click(p, MERGE)], ['merge on again', (p) => click(p, MERGE)]]);
  R.trainctl_before_load = await scenario({ merge_on_pass: false, push_on_merge: true }, [load,
    ['merge on', (p) => click(p, MERGE)]]);
  R.trainctl_after_load = await scenario({ merge_on_pass: false, push_on_merge: false }, [load,
    ['trainctl push on, then merge on', (p) => { p.srv.state.push_on_merge = true; click(p, MERGE); }]]);
  R.load_read_fails = await scenario({ merge_on_pass: false, push_on_merge: true }, [
    ['load, read fails', async (p) => { p.srv.getFails = true; p.wire(); }],
    ['server back, merge on', (p) => { p.srv.getFails = false; click(p, MERGE); }]]);
  R.untick_stored_push = await scenario({ merge_on_pass: false, push_on_merge: true }, [load,
    ['push off while merge off', (p) => click(p, PUSH)]]);
  const crossed = (applyOrder, answerOrder) => async (p) => {
    p.srv.hold = true; click(p, PUSH); click(p, MERGE);          // push on, then merge off
    const [P, M] = p.srv.pending; const job = { P, M };
    for (const k of applyOrder) job[k].apply();
    for (const k of answerOrder) { job[k].answer(); await flush(); }
    p.srv.hold = false;
  };
  R.crossed_PM_MP = await scenario({ merge_on_pass: true, push_on_merge: false }, [load,
    ['two saves crossed', crossed(['P', 'M'], ['M', 'P'])], ['merge on', (p) => click(p, MERGE)]]);
  R.crossed_MP_PM = await scenario({ merge_on_pass: true, push_on_merge: false }, [load,
    ['two saves crossed', crossed(['M', 'P'], ['P', 'M'])], ['merge on', (p) => click(p, MERGE)]]);
  R.half_failed_save = await scenario({ merge_on_pass: true, push_on_merge: true }, [load,
    ['merge off, push write fails', (p) => { p.srv.halfFailNext = true; click(p, MERGE); }]]);
  R.merge_flip_answered_backwards = await scenario({ merge_on_pass: true, push_on_merge: true }, [load,
    ['off then on, answers reversed', async (p) => {
      p.srv.hold = true; click(p, MERGE); click(p, MERGE);
      const [off, on] = p.srv.pending; off.apply(); on.apply();
      on.answer(); await flush(); off.answer(); await flush(); p.srv.hold = false; }]]);
  R.slow_first_read = await scenario({ merge_on_pass: false, push_on_merge: true }, [
    ['load read slow, merge on, newer read lands first', async (p) => {
      p.srv.holdGets = true; p.wire();                    // read 1: merge off, push on (held)
      click(p, MERGE); await flush();                     // save lands, read 2 (held): both on
      p.srv.gets[1](); await flush(); p.srv.gets[0](); await flush();   // read 1 arrives LAST
      p.srv.holdGets = false; }]]);
  console.log(JSON.stringify(R));
})().catch((e) => { console.error(e.stack || e); process.exit(1); });
"""


def _run_merge_push_harness(js_path) -> dict:
    import json
    import shutil
    import subprocess
    run = subprocess.run([shutil.which("node"), "-e", _MERGE_PUSH_HARNESS, str(js_path)],
                         capture_output=True, text=True, encoding="utf-8")
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout)


@pytest.mark.skipif(__import__("shutil").which("node") is None, reason="node not installed")
def test_settings_page_push_switch_always_tells_the_truth():
    """SET-02. The Push box was unticked on screen whenever Merge was off, before the Merge save
    looked at it, so the server kept push_on_merge=true. Ticking Merge again then armed a push
    the page showed as OFF. After every settled step, in every scenario, both boxes and readouts
    must match what the server holds: page clicks, trainctl changes before and after the page
    loaded, a failed first read, crossed saves answered out of order, a half-failed save."""
    from pathlib import Path
    res = _run_merge_push_harness(Path(__file__).resolve().parents[1] / "static" / "settings.js")

    for name, run in res.items():
        for s in run["steps"]:
            if name == "load_read_fails" and s["step"] == "load, read fails":
                continue                                   # checked below: it says it does not know
            assert s["wrong"] == [], (name, s)

    def step(name, i):
        return res[name]["steps"][i]

    # Turning Merge off on the page clears Push on the server too, so ticking it again is merge-only.
    assert step("page_path", 1)["server"] == {"merge_on_pass": False, "push_on_merge": False}
    assert step("page_path", 2)["server"] == {"merge_on_pass": True, "push_on_merge": False}
    # Push set by trainctl while Merge is off: shown, and it can be unticked without arming it.
    assert step("trainctl_before_load", 0)["seen"]["push_readout"] == "on once Merge is on"
    assert step("trainctl_after_load", 1)["seen"]["push_readout"] == "on"
    assert step("untick_stored_push", 1)["server"] == {"merge_on_pass": False, "push_on_merge": False}
    # A failed first read says so instead of painting OFF as if it were known.
    failed = step("load_read_fails", 0)["seen"]
    assert failed["merge_readout"] == failed["push_readout"] == "unknown"
    assert any("Could not read Merge/Push" in t for t in res["load_read_fails"]["status"])
    # The half-failed save left merge off + push on: the page shows exactly that and reports it.
    assert step("half_failed_save", 1)["server"] == {"merge_on_pass": False, "push_on_merge": True}
    assert any("Merge on pass save failed" in t for t in res["half_failed_save"]["status"])


def test_merge_off_with_push_off_in_one_save(client):
    """The Settings page turns Merge off with ONE save carrying both keys."""
    client.post("/api/train/settings", json={"merge_on_pass": True})
    client.post("/api/train/settings", json={"push_on_merge": True})
    r = client.post("/api/train/settings", json={"merge_on_pass": False, "push_on_merge": False})
    assert r.status_code == 200
    assert r.json()["merge_on_pass"] is False and r.json()["push_on_merge"] is False
    g = client.get("/api/train/settings").json()
    assert g["merge_on_pass"] is False and g["push_on_merge"] is False

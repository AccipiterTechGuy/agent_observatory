# TRAIN-MODULE: trainctl — see /train + docs/archive/CREW_TRAIN_PLAN.md
"""test_trainctl — the Crew Train CLI (phase T1.6) driven end-to-end over the app.

``train_cli`` is a THIN HTTP client to the observatory's ``/api/train/*``. These
tests point it at a FastAPI ``TestClient`` bound to the real app + a throwaway
``OBSERVATORY_TRAIN_DIR`` (the same isolation ``test_train_store`` uses), so the
CLI drives the SAME store the /train page does — no live :8031, no real board file
touched. The TestClient is created but NEVER entered as a context manager, so the
app's lifespan (background poller + loop_engine) never starts.

Covers the whole flow the briefing calls for: add → spec → loadout (partial, with an
``auto``) → seal → move on_rails → pull back (unseals) → engine-owned refusal →
``agent=auto`` rejection surfaced → delete, plus ``--spec-file`` and ``--json`` shape,
and the observatory-down exit-2 path.
"""
from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout

import httpx
import pytest
from starlette.testclient import TestClient

# The T1.5 agent_config shape (models + efforts + role_defaults) — same as the store test.
_CFG = {
    "agents": {
        "claude": {"setup_template": ["/model {model}", "/effort {effort}"],
                   "models": ["fable", "opus", "sonnet", "haiku"],
                   "efforts": ["low", "medium", "high", "xhigh", "max"]},
        "codex": {"setup_template": ["/model {model}", "/effort {effort}"],
                  "models": ["gpt-5.5"],
                  "efforts": ["minimal", "low", "medium", "high", "xhigh"]},
        "opencode": {"setup_template": ["/model {model}"], "models": ["big-pickle"], "efforts": []},
    },
    "role_defaults": {
        "SU": {"agent": "claude", "model": "opus", "effort": "high"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    },
}


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """`train_cli` wired to a TestClient over a throwaway train dir."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    (tmp_path / "train" / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    # crew_train.* toggles live in the OPERATOR settings YAML, not the train dir — isolate it
    # too, else `trainctl settings` tests would read/write the real repo config.
    monkeypatch.setenv(
        "OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "operator_settings.yaml"))

    import app as appmod
    import train_cli

    # NOT a context manager → the app lifespan (poller + loop_engine) never fires.
    tc = TestClient(appmod.app)

    class _NoCtx:
        def __enter__(self):
            return tc

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(train_cli, "_client", lambda *a, **k: _NoCtx())
    return train_cli


def _run(cli, argv):
    """Run a CLI command; return (exit_code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def _card(cli, slug):
    code, out, err = _run(cli, ["show", slug, "--json"])
    assert code == 0, err
    return json.loads(out)


# --------------------------------------------------------------------- full flow
def test_full_flow(cli, tmp_path):
    # add ------------------------------------------------------------------
    code, out, err = _run(cli, ["add", "--title", "Add auth"])
    assert code == 0, err
    assert "add-auth" in out
    card = _card(cli, "add-auth")
    assert card["status"] == "designing"
    assert card["sealed"] is False

    # spec -----------------------------------------------------------------
    code, out, err = _run(cli, ["spec", "add-auth", "--spec", "do the thing\n"])
    assert code == 0, err
    assert _card(cli, "add-auth")["spec"] == "do the thing\n"

    # loadout partial — change ONLY SU (agent+model+effort); CO/AU untouched -----
    code, out, err = _run(cli, ["loadout", "add-auth", "SU=codex:gpt-5.5:high"])
    assert code == 0, err
    lo = _card(cli, "add-auth")["loadout"]
    assert lo["SU"] == {"agent": "codex", "model": "gpt-5.5", "effort": "high"}
    assert lo["CO"]["agent"] == "claude"   # default preserved
    assert lo["AU"]["agent"] == "codex"    # default preserved

    # move to the fitting yard --------------------------------------------
    code, out, err = _run(cli, ["move", "add-auth", "loadout"])
    assert code == 0, err
    assert _card(cli, "add-auth")["status"] == "loadout"

    # unsealed → on_rails: the SERVER's seal gate speaks (400 → exit 1) ----
    code, out, err = _run(cli, ["move", "add-auth", "on_rails"])
    assert code == 1
    assert "not sealed" in err
    assert out == ""

    # seal without a repo: the T1.7 gate refuses (repo_path required) ------
    code, out, err = _run(cli, ["seal", "add-auth"])
    assert code == 1
    assert "repo path required" in err

    # set the repo (an existing dir), then seal + ride ---------------------
    code, out, err = _run(cli, ["loadout", "add-auth", "--repo", str(tmp_path)])
    assert code == 0, err
    code, out, err = _run(cli, ["seal", "add-auth"])
    assert code == 0, err
    code, out, err = _run(cli, ["move", "add-auth", "on_rails"])
    assert code == 0, err
    on = _card(cli, "add-auth")
    assert on["status"] == "on_rails" and on["sealed"] is True

    # pull back to LOADOUT → unseals --------------------------------------
    code, out, err = _run(cli, ["move", "add-auth", "loadout"])
    assert code == 0, err
    assert _card(cli, "add-auth")["sealed"] is False

    # engine-owned transition refused CLIENT-side (no server call) --------
    code, out, err = _run(cli, ["move", "add-auth", "in_progress"])
    assert code == 1
    assert "engine-owned transition (T2)" in err

    # agent=auto rejection surfaced VERBATIM from the server --------------
    code, out, err = _run(cli, ["loadout", "add-auth", "SU=auto"])
    assert code == 1
    assert "auto" in err   # server: "unknown agent for SU: 'auto'"

    # delete needs --yes ---------------------------------------------------
    code, out, err = _run(cli, ["delete", "add-auth"])
    assert code == 1
    assert "--yes" in err
    code, out, err = _run(cli, ["delete", "add-auth", "--yes"])
    assert code == 0, err
    assert "deleted add-auth" in out

    # gone -----------------------------------------------------------------
    code, out, err = _run(cli, ["show", "add-auth"])
    assert code == 1
    assert "no card: add-auth" in err


# ------------------------------------------------------------------- loadout edges
def test_loadout_partial_fields_leave_others(cli):
    _run(cli, ["add", "--title", "Fit me"])
    _run(cli, ["loadout", "fit-me", "SU=claude:opus:high"])
    # change ONLY the effort (empty agent + model segments) → agent/model survive
    code, out, err = _run(cli, ["loadout", "fit-me", "SU=::max"])
    assert code == 0, err
    assert _card(cli, "fit-me")["loadout"]["SU"] == {
        "agent": "claude", "model": "opus", "effort": "max"}


def test_loadout_auto_clears_model(cli):
    _run(cli, ["add", "--title", "Clear me"])
    _run(cli, ["loadout", "clear-me", "SU=claude:opus:high"])
    # 'auto' is the explicit omit-the-line sentinel for model/effort
    code, out, err = _run(cli, ["loadout", "clear-me", "SU=:auto:auto"])
    assert code == 0, err
    su = _card(cli, "clear-me")["loadout"]["SU"]
    assert su == {"agent": "claude", "model": "auto", "effort": "auto"}


def test_loadout_bad_role_is_client_error(cli):
    _run(cli, ["add", "--title", "Roled"])
    code, out, err = _run(cli, ["loadout", "roled", "XX=claude"])
    assert code == 1
    assert "unknown role" in err


# ------------------------------------------------------------------- spec-file / json
def test_spec_file_read(cli, tmp_path):
    f = tmp_path / "spec.md"
    f.write_text("# Spec\nline two\n", encoding="utf-8")
    code, out, err = _run(cli, ["add", "--title", "From file", "--spec-file", str(f)])
    assert code == 0, err
    slug = out.split()[1]
    card = _card(cli, slug)
    assert card["spec"] == "# Spec\nline two\n"
    # T6: --spec-file ALSO records its own path as `spec_file` (a later SHIP archives it).
    assert card["spec_file"] == str(f)


def test_spec_file_not_recorded_when_inline_spec_used(cli):
    code, out, err = _run(cli, ["add", "--title", "Inline", "--spec", "hello"])
    assert code == 0, err
    assert _card(cli, "inline")["spec_file"] == ""


def test_spec_command_spec_file_records_path(cli, tmp_path):
    _run(cli, ["add", "--title", "Later filed"])
    f = tmp_path / "docs" / "todo" / "PLAN.md"
    f.parent.mkdir(parents=True)
    f.write_text("do the thing\n", encoding="utf-8")
    code, out, err = _run(cli, ["spec", "later-filed", "--spec-file", str(f)])
    assert code == 0, err
    card = _card(cli, "later-filed")
    assert card["spec"] == "do the thing\n"
    assert card["spec_file"] == str(f)


# rework #1 (auditor NEEDS_FIX): trainctl's contract is `spec_file` RELATIVE to the card's
# repo — an absolute --spec-file that lands INSIDE the --repo given in the same `add` call
# must be normalized, else the SHIP-time todo/->archive/ check (relative-path only) falsely
# no-ops instead of archiving. Exact repro shape the auditor reported (add --repo + an
# absolute --spec-file under it).
def test_add_repo_and_absolute_spec_file_under_it_normalizes_relative(cli, tmp_path):
    repo = tmp_path / "repo"
    doc = repo / "docs" / "todo" / "PLAN.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("do the thing\n", encoding="utf-8")
    code, out, err = _run(cli, ["add", "--title", "Filed Abs", "--repo", str(repo),
                                "--spec-file", str(doc)])
    assert code == 0, err
    card = _card(cli, "filed-abs")
    assert _same_path(card["repo_path"], repo)
    assert card["spec_file"] == "docs/todo/PLAN.md"


def test_spec_command_absolute_spec_file_under_existing_repo_normalizes(cli, tmp_path):
    repo = tmp_path / "repo2"
    doc = repo / "docs" / "todo" / "OTHER.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("x\n", encoding="utf-8")
    _run(cli, ["add", "--title", "Repo Set", "--repo", str(repo)])
    code, out, err = _run(cli, ["spec", "repo-set", "--spec-file", str(doc)])
    assert code == 0, err
    assert _card(cli, "repo-set")["spec_file"] == "docs/todo/OTHER.md"


def test_absolute_spec_file_then_later_loadout_repo_normalizes(cli, tmp_path):
    repo = tmp_path / "repo3"
    doc = repo / "docs" / "todo" / "LATER.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("y\n", encoding="utf-8")
    _run(cli, ["add", "--title", "Later Repo", "--spec-file", str(doc)])
    assert _card(cli, "later-repo")["spec_file"] == str(doc)    # not yet relativizable
    _run(cli, ["loadout", "later-repo", "--repo", str(repo)])
    assert _card(cli, "later-repo")["spec_file"] == "docs/todo/LATER.md"


def test_absolute_spec_file_outside_repo_left_unchanged(cli, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("z\n", encoding="utf-8")
    repo = tmp_path / "repo4"
    repo.mkdir()
    code, out, err = _run(cli, ["add", "--title", "Outside", "--repo", str(repo),
                                "--spec-file", str(outside)])
    assert code == 0, err
    assert _card(cli, "outside")["spec_file"] == str(outside)


def test_show_plain_renders_spec_file(cli, tmp_path):
    f = tmp_path / "spec.md"
    f.write_text("goal\n", encoding="utf-8")
    _run(cli, ["add", "--title", "Shown", "--spec-file", str(f)])
    code, out, err = _run(cli, ["show", "shown"])
    assert code == 0, err
    assert f"spec_file: {f}" in out

    _run(cli, ["add", "--title", "Unset"])
    code, out, err = _run(cli, ["show", "unset"])
    assert code == 0, err
    assert "spec_file: (unset)" in out


def test_add_repo_roundtrip(cli, tmp_path):
    # BAKER→TRAIN M1 parity: `add --repo` mints the card AND sets its 📁 repo path in one
    # shot (create then a server-canonicalised repo update). tmp_path is outside home so it
    # round-trips as the absolute path; the CLI passes it through, the server normalises.
    code, out, err = _run(cli, ["add", "--title", "With repo", "--repo", str(tmp_path)])
    assert code == 0, err
    assert "📁 repo:" in out
    card = _card(cli, "with-repo")
    assert card["status"] == "designing"
    assert _same_path(card["repo_path"], tmp_path)
    # add WITHOUT --repo leaves it unset (no regression).
    _run(cli, ["add", "--title", "No repo"])
    assert _card(cli, "no-repo")["repo_path"] == ""


def test_list_json_and_plain(cli):
    _run(cli, ["add", "--title", "One"])
    _run(cli, ["add", "--title", "Two"])

    code, out, err = _run(cli, ["list", "--json"])
    assert code == 0, err
    cards = json.loads(out)
    assert isinstance(cards, list)
    assert {"one", "two"} <= {c["slug"] for c in cards}

    code, out, err = _run(cli, ["list"])
    assert code == 0, err
    assert "DESIGNING" in out
    assert "one" in out and "unsealed" in out


def test_show_plain_renders_spec(cli):
    _run(cli, ["add", "--title", "Readable", "--spec", "hello world"])
    code, out, err = _run(cli, ["show", "readable"])
    assert code == 0, err
    assert "status:   designing" in out
    assert "hello world" in out


# ------------------------------------------------------------------- settings
def test_settings_read_defaults(cli):
    code, out, err = _run(cli, ["settings"])
    assert code == 0, err
    assert "autofeed:" in out and "off" in out
    assert "merge_on_pass:" in out
    assert "push_on_merge:" in out
    assert "autoclose_panes:" in out
    assert "autoclose_delay_minutes:" in out and "15" in out


def test_settings_toggle_roundtrip(cli):
    # off -> on -> off, reading back in between (round-trips through the real API,
    # no direct file writes — the store is behind /api/train/settings).
    code, out, err = _run(cli, ["settings", "autofeed", "on"])
    assert code == 0, err
    assert "autofeed: on" in out
    code, out, err = _run(cli, ["settings"])
    assert code == 0, err
    assert "autofeed:                 on" in out

    code, out, err = _run(cli, ["settings", "autofeed", "off"])
    assert code == 0, err
    assert "autofeed: off" in out
    code, out, err = _run(cli, ["settings"])
    assert code == 0, err
    assert "autofeed:                 off" in out


def test_settings_arm_warnings(cli):
    # Arming autofeed / push-on-merge prints a one-line "this is now live" warning.
    code, out, err = _run(cli, ["settings", "autofeed", "on"])
    assert code == 0, err
    assert "depart automatically" in out

    code, out, err = _run(cli, ["settings", "push-on-merge", "on"])
    assert code == 0, err
    assert "auto-push" in out

    # flipping OFF (or a non-arming toggle) prints no warning
    code, out, err = _run(cli, ["settings", "autofeed", "off"])
    assert code == 0, err
    assert "depart automatically" not in out

    code, out, err = _run(cli, ["settings", "merge-on-pass", "on"])
    assert code == 0, err
    assert "merge_on_pass: on" in out
    assert "warning" not in out


def test_settings_autoclose_delay(cli):
    code, out, err = _run(cli, ["settings", "autoclose-delay", "30"])
    assert code == 0, err
    assert "autoclose_delay_minutes: 30" in out
    code, out, err = _run(cli, ["settings"])
    assert code == 0, err
    assert "autoclose_delay_minutes:  30" in out


def test_settings_bad_bool_value(cli):
    code, out, err = _run(cli, ["settings", "autofeed", "maybe"])
    assert code == 1
    assert "bad value 'maybe'" in err


def test_settings_bad_delay_value(cli):
    code, out, err = _run(cli, ["settings", "autoclose-delay", "abc"])
    assert code == 1
    assert "bad value 'abc'" in err


def test_settings_missing_value(cli):
    code, out, err = _run(cli, ["settings", "autofeed"])
    assert code == 1
    assert "missing value for autofeed" in err


def test_settings_bad_key_rejected_by_argparse(cli):
    code, out, err = _run(cli, ["settings", "bogus", "on"])
    assert code != 0
    assert "invalid choice" in err


# ------------------------------------------------------------------- transport
def test_observatory_down_exit_2(cli, monkeypatch):
    class _Boom:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def get(self, *a, **k):
            raise httpx.ConnectError("connection refused")

        def post(self, *a, **k):
            raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(cli, "_client", lambda *a, **k: _Boom())
    code, out, err = _run(cli, ["list"])
    assert code == 2
    assert "observatory not running" in err
    assert "restart_observatory.sh" in err


def _same_path(stored: str, expected) -> bool:
    """The card holds the server-normalised form: the absolute path when it is outside home, or
    "~/…" when it is under it — on Windows pytest's temp dir IS under the home folder."""
    import os
    return (os.path.normcase(os.path.normpath(os.path.expanduser(stored)))
            == os.path.normcase(os.path.normpath(str(expected))))

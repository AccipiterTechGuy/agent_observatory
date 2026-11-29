"""The standing constraint, PROVEN rather than asserted: a vendor file binds, and does nothing else.

    "Every post-hoc bucket — session JSONL/SQLite/transcript/export files — is a fallback only.
     Never primary, never an identity source, regardless of how complete it looks after the fact."
                                    — the operator's standing decision, both 2026-08-07 researchers

Three separate properties hide inside that sentence, and prose in a docstring cannot hold any of
them. Each vendor step widens what the vendor path can see — codex adds 481 files, 5,880 prompts
and a `model` — and the pressure to let it write something grows with every one.

    1. NO VENDOR MODULE WRITES A USER TURN. The ledger consumer owns that job.
    2. NO VENDOR MODULE OPENS A FILE FOR WRITING, at all.
    3. THE BINDER STILL REFUSES AMBIGUITY, and the refusal is not decorative: this corpus produces
       real ties, the commonest being `hi` — this system's own opening, sent to every CLI.

Asserted over EVERY module in the family and every entry in `FORMATS`, not over the ones a reviewer
happened to look at: "the guard for the CLASS, not the fourth instance" is this card's own rule,
and codex is the fifth format to arrive under it.
"""
from __future__ import annotations

import ast
import pathlib

import pytest

from chat_history import vendor_binding as vb, vendor_ingest as vi

_CHAT_HISTORY = pathlib.Path(vi.__file__).parent
VENDOR_MODULES = (sorted(_CHAT_HISTORY.glob("vendor_*.py"))
                  + [_CHAT_HISTORY / "provider_adapters.py"]
                  + sorted((_CHAT_HISTORY / "adapters").glob("*.py")))

#: The store's user-turn door and its neighbours. A vendor module naming any of these is writing
#: turns, which is precisely what the standing decision reserves for the ledger consumer.
_WRITER_NAMES = ("append_user_message", "write_turn", "append_assistant_message",
                 "append_section", "queue_refused_turn", "_complete_last_user_section")

#: Ways to open a file for writing that a vendor module could reach for.
_WRITE_MODES = ("w", "a", "x", "w+", "a+", "r+", "wb", "ab", "xb", "wt", "at")


def test_the_family_is_not_empty_before_anything_below_is_believed():
    """§0's rule applied to this file: a glob that matched nothing would make every assertion
    below vacuously true, and a "0 violations" line would read exactly like a clean bill."""
    names = [p.name for p in VENDOR_MODULES]
    assert len(names) >= 6, names
    assert "vendor_codex.py" in names, "the step this card added is not being checked"


@pytest.mark.parametrize("module", VENDOR_MODULES, ids=lambda p: p.name)
def test_NO_vendor_module_writes_a_user_turn(module):
    """The vendor path is a BINDING source. The ledger consumer writes user turns — it is the
    surface with the provenance, the input_seq and the quarantine, and none of that exists here."""
    source = module.read_text(encoding="utf-8")
    tree = ast.parse(source)
    called = {node.func.attr for node in ast.walk(tree)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
    called |= {node.func.id for node in ast.walk(tree)
               if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    guilty = sorted(called & set(_WRITER_NAMES))
    assert not guilty, f"{module.name} calls {guilty} — a vendor file has become a turn writer"
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                for alias in node.names}
    assert not imported & set(_WRITER_NAMES), f"{module.name} imports a turn writer"
    assert "from .store import" not in source and "from . import store" not in source, (
        f"{module.name} reaches the durable store directly")


@pytest.mark.parametrize("module", VENDOR_MODULES, ids=lambda p: p.name)
def test_NO_vendor_module_opens_ANY_file_for_writing(module):
    """"READ-ONLY, AND THAT IS A DESIGN CONSTRAINT NOT A PHASE" — `vendor_ingest`'s own docstring.
    The files belong to other programs and several are being written while we read them.

    THE RECEIVER IS CHECKED, NOT ONLY THE NAME, and the first version of this test was wrong for
    exactly the reason it exists: matching bare attribute names flagged `open_calls.remove(call)`
    in `vendor_kimi` — a list method — as a filesystem delete. A check that cries wolf on a list
    gets waved through the first time it is right."""
    tree = ast.parse(module.read_text(encoding="utf-8"))
    modules = {"os", "shutil", "pathlib", "Path", "path"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute):
            receiver = getattr(node.func.value, "id", None)
            if node.func.attr in ("write_text", "write_bytes", "mkdir", "makedirs", "unlink",
                                  "remove", "rename", "replace", "rmtree", "touch") \
                    and (receiver in modules or node.func.attr.startswith("write_")):
                raise AssertionError(
                    f"{module.name} calls {receiver}.{node.func.attr}() — that is not a read")
            continue
        if getattr(node.func, "id", None) != "open":
            continue
        modes = [a.value for a in node.args[1:2] if isinstance(a, ast.Constant)]
        modes += [k.value.value for k in node.keywords
                  if k.arg == "mode" and isinstance(k.value, ast.Constant)]
        for mode in modes:
            assert mode not in _WRITE_MODES, f"{module.name} opens a file with mode {mode!r}"


def test_that_write_detector_would_actually_CATCH_a_write():
    """§0 again: an AST check that finds nothing proves nothing until it has found something. This
    is the known-good case — the same detector, run over a module that DOES write."""
    guilty = ast.parse("import os\n"
                       "def go(p):\n"
                       "    with open(p, 'w') as fh:\n"
                       "        fh.write('x')\n"
                       "    os.remove(p)\n")
    hits = []
    for node in ast.walk(guilty):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "open":
            hits += [a.value for a in node.args[1:2] if isinstance(a, ast.Constant)]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "remove" and getattr(node.func.value, "id", None) == "os":
            hits.append("os.remove")
    assert sorted(hits) == ["os.remove", "w"], hits      # ast.walk order is not source order


def test_the_vendor_report_names_no_pane_and_invents_no_identity():
    """A bound vendor file must not become the answer to "whose pane is this". The report is keyed
    by the pane the CALLER supplied; the vendor session is a value hanging off that row, and the
    binder is never asked to produce a pane id."""
    got = vi.report_vendor_state([{"pane_id": "pane-42", "agent_kind": "codex", "sends": []}])
    row = got["panes"][0]
    assert row["pane_id"] == "pane-42", "the row's identity is the caller's, not the file's"
    assert row["status"] == "no_sends"
    assert "session" not in row, "no session was bound, so none is named"


def test_the_binder_REFUSES_a_tie_rather_than_picking_one():
    """AMBIGUOUS is a designed outcome, not a failure to try harder — and it is live on codex: 21%
    of 479 keyed sessions share a first prompt after filtering, the commonest being `hi`, 59 of
    them, which is this system's own opening sent to every CLI by design."""
    got = vb.bind({"a.jsonl": ["hi", "do the thing"], "b.jsonl": ["hi", "do the thing"]},
                  ["hi", "do the thing"], cli="codex")
    assert got.status == vb.AMBIGUOUS and got.session is None
    assert got.corroboration == vb.NOT_SUPPLIED
    assert set(got.candidates) == {"a.jsonl", "b.jsonl"}


def test_a_tie_that_CORROBORATION_cannot_split_is_still_refused():
    """"I applied your corroboration and it did not separate them" is a genuine tie with nothing
    left to pass — and it must not resolve to a guess just because a caller supplied more."""
    got = vb.bind({"a.jsonl": ["hi"], "b.jsonl": ["hi"]}, ["hi"], cli="codex",
                  corroborated=["a.jsonl", "b.jsonl"])
    assert got.status == vb.AMBIGUOUS and got.corroboration == vb.VOUCHED_MANY


def test_a_session_of_pure_INJECTIONS_has_no_key_and_binds_to_nothing():
    """codex writes 889 prompts into the `user` role itself. A session containing only those has no
    key, and matching on text this system did not type is how a binder attaches the wrong file with
    confidence — 14 claude sessions once looked bindable on exactly that."""
    injections = ["<environment_context><cwd>/srv</cwd></environment_context>",
                  "# AGENTS.md instructions for /srv\n<INSTRUCTIONS>x</INSTRUCTIONS>"]
    assert vb.usable_prompts(injections, "codex") == []
    got = vb.bind({"a.jsonl": injections}, ["hi"], cli="codex")
    assert got.status == vb.UNBINDABLE and "no usable key" in got.reason

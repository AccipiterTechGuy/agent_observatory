"""heads/qa/virtual_mic.py must never leave an owned QA module behind
(AU rework #2: a failed remap load orphaned the feed sink)."""
from __future__ import annotations

import importlib.util
import os

import pytest

_PATH = os.path.join(os.path.dirname(__file__), "..", "qa", "virtual_mic.py")


class FakePactl:
    def __init__(self, fail_remap=False):
        self.fail_remap = fail_remap
        self.modules = {}          # id -> args
        self.calls = []
        self.next_id = 100

    def __call__(self, *args, check=False):
        self.calls.append(args)
        if args[:1] == ("load-module",):
            if self.fail_remap and args[1] == "module-remap-source":
                raise SystemExit("pactl load-module module-remap-source failed: boom")
            mid = str(self.next_id)
            self.next_id += 1
            self.modules[mid] = (args[1], " ".join(args[2:]))
            return mid
        if args[:1] == ("unload-module",):
            self.modules.pop(args[1], None)
            return ""
        if args[:3] == ("list", "short", "modules"):
            return "\n".join(f"{m}\t{mod}\t{a}" for m, (mod, a) in self.modules.items())
        if args[:1] in (("get-default-source",), ("get-default-sink",)):
            return "dflt"
        return ""


@pytest.fixture
def vm(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("virtual_mic_under_test", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "STATE", str(tmp_path / "state.json"))
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    return mod


def test_failed_remap_load_unloads_the_feed_sink_and_leaves_no_state(vm, monkeypatch):
    fake = FakePactl(fail_remap=True)
    monkeypatch.setattr(vm, "pactl", fake)
    with pytest.raises(SystemExit):
        vm.up()
    assert fake.modules == {}, "the feed sink was orphaned"
    assert ("unload-module", "100") in fake.calls
    assert not os.path.exists(vm.STATE)


def test_up_then_down_unloads_both_remap_first(vm, monkeypatch):
    fake = FakePactl()
    monkeypatch.setattr(vm, "pactl", fake)
    out = vm.up()
    assert out["modules"] == ["100", "101"] and len(fake.modules) == 2
    res = vm.down()
    assert res["unloaded"] == ["101", "100"] and fake.modules == {}
    assert not os.path.exists(vm.STATE)


def test_down_without_state_still_finds_its_own_modules_only(vm, monkeypatch):
    fake = FakePactl()
    fake.modules = {"7": ("module-null-sink", "sink_name=someone_else"),
                    "8": ("module-null-sink", f"sink_name={vm.FEED} rate=16000"),
                    "9": ("module-remap-source",
                          f"master={vm.FEED}.monitor source_name={vm.VMIC} channel_map=mono")}
    monkeypatch.setattr(vm, "pactl", fake)
    res = vm.down()
    assert res["unloaded"] == ["9", "8"]
    assert fake.modules == {"7": ("module-null-sink", "sink_name=someone_else")}


def test_stale_saved_ids_never_unload_unrelated_modules(vm, monkeypatch):
    """AU rework #3: ids in an old state file were reused by other modules."""
    import json
    with open(vm.STATE, "w", encoding="utf-8") as fh:
        json.dump({"feed_module": "100", "vmic_module": "101"}, fh)
    fake = FakePactl()
    fake.modules = {"100": ("module-null-sink", "sink_name=unrelated_sink"),
                    "101": ("module-remap-source", "source_name=someone_else"),
                    "102": ("module-null-sink", f"sink_name={vm.FEED}x"),   # prefix only
                    "103": ("module-loopback", f"source_name={vm.VMIC}")}   # wrong module
    before = dict(fake.modules)
    monkeypatch.setattr(vm, "pactl", fake)
    res = vm.down()
    assert res["unloaded"] == [] and fake.modules == before
    assert res["stale_saved_ids_ignored"] == ["100", "101"]
    assert not any(c[0] == "unload-module" for c in fake.calls)
    assert not os.path.exists(vm.STATE)


def test_stale_ids_plus_real_hcqa_modules_unloads_only_the_hcqa_ones(vm, monkeypatch):
    import json
    with open(vm.STATE, "w", encoding="utf-8") as fh:
        json.dump({"feed_module": "100", "vmic_module": "101"}, fh)
    fake = FakePactl()
    fake.modules = {"100": ("module-null-sink", "sink_name=unrelated_sink"),
                    "205": ("module-null-sink", f"sink_name={vm.FEED} channel_map=mono"),
                    "206": ("module-remap-source", f"source_name={vm.VMIC}")}
    monkeypatch.setattr(vm, "pactl", fake)
    assert vm.down()["unloaded"] == ["206", "205"]
    assert fake.modules == {"100": ("module-null-sink", "sink_name=unrelated_sink")}

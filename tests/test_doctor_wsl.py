"""`suitectl doctor` tells the WSL truth — and tells plain Linux exactly nothing new.

Train card **W1 — Windows/WSL2 install doc + `doctor` capability truth** (2026-07-20,
synthesis §5). The card ships NO Windows support claim: every WSL2 runtime row is born
`expected-ok-untested` and only card W2 (the hardware gate) may flip it. These tests are
the machine-checkable half of that promise:

* the four classifications (plain Linux / WSL2 / WSL1 / undetermined-microsoft) from a
  mocked `/proc/sys/kernel/osrelease` — no Windows hardware needed;
* WSL1 refuses **loudly**: the message, the fix line, every runtime row downgraded to
  `unsupported:`, and a non-zero `doctor` exit code;
* an unrecognised microsoft-ish kernel never guesses `supported`;
* **zero Linux regression**: on a plain host the report gains no key and the printed
  output gains no line — the WSL2 rendering is proven to be exactly "plain output + the
  host line + the capability block", so nothing else can have moved.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import suitectl
from suite_control import platform as platform_seam
from suite_control.config import load_config
from suite_control.manager import SuiteManager
from suite_control.platform.linux import wsl

# Real-world kernel strings. The WSL1 one is the exact kernel from codex issue #16076
# (synthesis §2.3) — the environment where bwrap is known to fail.
PLAIN = "6.17.0-35-generic"
WSL2_KERNEL = "5.15.167.4-microsoft-standard-WSL2"
WSL2_OLD_KERNEL = "4.19.128-microsoft-standard"
WSL1_KERNEL = "4.4.0-22621-Microsoft"
ODD_KERNEL = "5.10.16.3-microsoft-experimental"


def _osrelease(tmp_path: Path, kernel: str) -> Path:
    path = tmp_path / "osrelease"
    path.write_text(kernel + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("kernel,expected", [
    (PLAIN, None),
    ("6.8.0-45-lowlatency", None),
    (WSL2_KERNEL, wsl.WSL2),
    (WSL2_OLD_KERNEL, wsl.WSL2),
    (WSL1_KERNEL, wsl.WSL1),
    (ODD_KERNEL, wsl.UNDETERMINED),
])
def test_classify_reads_the_kernel_string(kernel, expected):
    assert wsl.classify(kernel) == expected


def test_plain_linux_has_no_flavor_at_all(tmp_path):
    assert wsl.detect(_osrelease(tmp_path, PLAIN)) is None


def test_unreadable_proc_is_treated_as_plain_linux(tmp_path):
    """A host whose /proc cannot answer must never be told anything about Windows."""
    assert wsl.read_osrelease(tmp_path / "does-not-exist") == ""
    assert wsl.detect(tmp_path / "does-not-exist") is None


def test_wsl2_rows_are_born_untested_and_claim_nothing(tmp_path):
    flavor = wsl.detect(_osrelease(tmp_path, WSL2_KERNEL))
    assert flavor is not None
    assert flavor.kind == wsl.WSL2
    assert flavor.label == f"linux (WSL2 on Windows — kernel {WSL2_KERNEL})"
    assert flavor.section_title == "windows/wsl2 capability truth:"
    assert flavor.refused is False
    rows = {row.capability: row for row in flavor.capabilities}
    assert [row.capability for row in flavor.capabilities] == [
        "core web + ptyd", "crew jail (bwrap)", "voice (kokoro CPU)",
        "gpu tiers (CUDA)", "desktop launchers",
    ]
    for name in ("core web + ptyd", "crew jail (bwrap)", "voice (kokoro CPU)",
                 "gpu tiers (CUDA)"):
        assert rows[name].status == "expected-ok-untested"
    # W1 flips NOTHING to supported — that is card W2's job, and only on real hardware.
    assert not any(row.status == "supported" for row in flavor.capabilities)
    assert rows["crew jail (bwrap)"].note == "W2 runs the arena's real bwrap_argv"
    assert rows["gpu tiers (CUDA)"].note == "CUDA-in-WSL2: source-backed, unproven here"
    assert rows["desktop launchers"].status.startswith("unsupported: WSL has no Linux desktop")


def test_wsl1_is_refused_loudly_and_every_runtime_row_is_unsupported(tmp_path):
    flavor = wsl.detect(_osrelease(tmp_path, WSL1_KERNEL))
    assert flavor is not None
    assert flavor.kind == wsl.WSL1
    assert flavor.label == f"linux (WSL1 — kernel {WSL1_KERNEL})"
    assert flavor.refused is True
    assert flavor.refusal == ("WSL1 DETECTED: unsupported — the jail and file-watching "
                              "are known-broken here.")
    assert "wsl --set-version <distro> 2" in flavor.fix
    assert "docs/install-windows-wsl.md" in flavor.fix
    # Never degraded silently: no row survives as expected-ok-untested.
    assert all(row.status.startswith("unsupported:") for row in flavor.capabilities)


def test_undetermined_microsoft_kernel_never_guesses(tmp_path):
    flavor = wsl.detect(_osrelease(tmp_path, ODD_KERNEL))
    assert flavor is not None
    assert flavor.kind == wsl.UNDETERMINED
    assert flavor.label == f"linux (WSL, version undetermined — kernel {ODD_KERNEL})"
    assert flavor.refused is True
    # Both possibilities are stated; neither is asserted.
    assert "WSL2" in flavor.refusal and "WSL1" in flavor.refusal
    assert "wsl -l -v" in flavor.fix
    assert all(row.status.startswith("unsupported:") for row in flavor.capabilities)
    assert not any(row.status == "expected-ok-untested" for row in flavor.capabilities)


def test_a_checkout_on_a_windows_drive_is_warned_about(tmp_path):
    """Card D1 point 6: a `/mnt/c` checkout is *detected*, so `doctor` must really say so.

    9p I/O is slow and its inotify propagation is unreliable — for this suite that means
    crew worktree watches and train store watches can silently miss events (synthesis
    §2.3 / §4 item 9). The doc's hard rule is only enforceable if the tool checks it.
    """
    warning = wsl.drvfs_warning(Path("/mnt/c/Users/me/agent_observatory_v1"))
    assert warning.startswith("WARNING: this checkout is on a Windows drive (/mnt/c)")
    assert "9p" in warning and "docs/install-windows-wsl.md" in warning
    assert wsl.drvfs_warning(Path("/mnt/d/code/agent_observatory_v1")).startswith(
        "WARNING: this checkout is on a Windows drive (/mnt/d)")

    flavor = wsl.detect(_osrelease(tmp_path, WSL2_KERNEL),
                        root=Path("/mnt/c/Users/me/agent_observatory_v1"))
    assert flavor is not None and flavor.warnings == (warning,)
    # A warning is NOT capability truth: no row moves and the flavour is not refused.
    assert flavor.refused is False
    assert [row.status for row in flavor.capabilities] == [
        row.status for row in wsl.detect(_osrelease(tmp_path, WSL2_KERNEL)).capabilities]
    assert flavor.as_dict()["warnings"] == [warning]


@pytest.mark.parametrize("root", [
    None,                                   # caller did not supply one
    "/home/me/code/agent_observatory_v1",   # the documented, correct home
    "/mnt/wsl/some/path",                   # WSL's own internal mount, not a drive
    "/mnt/wslg/other",                       # ditto
    "/mnt",                                  # degenerate
])
def test_no_false_drive_alarm(root):
    assert wsl.drvfs_warning(None if root is None else Path(root)) == ""


def test_drive_warning_never_appears_off_wsl(tmp_path):
    """A plain-Linux host with a /mnt/c path is not a WSL hazard — and stays silent."""
    assert wsl.detect(_osrelease(tmp_path, PLAIN), root=Path("/mnt/c/anything")) is None


def _doctor(tmp_path: Path, flavor, monkeypatch) -> tuple[list[str], dict]:
    """Run `doctor` against an empty root with the host flavour forced, capturing lines."""
    monkeypatch.setattr(platform_seam, "detect_host_flavor", lambda root=None: flavor)
    lines: list[str] = []
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    manager = SuiteManager(config, output=lines.append)
    report = manager.doctor()
    return lines, report


def test_plain_linux_doctor_is_unchanged_and_wsl_is_purely_additive(tmp_path, monkeypatch):
    """The zero-regression gate, proven by difference rather than by assertion.

    `plain` is today's output. `wsl` must equal it with the host line inserted after
    `platform:` and the capability block appended — if anything else in doctor moved,
    this equality breaks.
    """
    plain, plain_report = _doctor(tmp_path, None, monkeypatch)
    assert "host_flavor" not in plain_report
    assert not any(line.startswith("host:") for line in plain)
    assert not any("wsl" in line.lower() for line in plain)

    flavor = wsl.detect(_osrelease(tmp_path, WSL2_KERNEL))
    wsl_lines, wsl_report = _doctor(tmp_path, flavor, monkeypatch)

    platform_index = next(i for i, line in enumerate(plain) if line.startswith("platform: "))
    expected = list(plain)
    expected.insert(platform_index + 1, f"host: {flavor.label}")
    expected.append("windows/wsl2 capability truth:")
    expected.extend([
        "  core web + ptyd        expected-ok-untested   (flips only when W2 passes)",
        "  crew jail (bwrap)      expected-ok-untested   (W2 runs the arena's real bwrap_argv)",
        "  voice (kokoro CPU)     expected-ok-untested",
        "  gpu tiers (CUDA)       expected-ok-untested   (CUDA-in-WSL2: source-backed, unproven here)",
        "  desktop launchers      unsupported: WSL has no Linux desktop — use the Windows browser",
    ])
    assert wsl_lines == expected

    # `doctor --json` carries the same truth as the rendered rows.
    assert wsl_report["host_flavor"]["kind"] == "wsl2"
    assert wsl_report["host_flavor"]["capabilities"][0] == {
        "capability": "core web + ptyd", "status": "expected-ok-untested",
        "note": "flips only when W2 passes",
    }
    # …and the plain report is otherwise identical, key for key.
    assert set(wsl_report) - set(plain_report) == {"host_flavor"}


def test_wsl1_doctor_prints_the_refusal_immediately_and_exits_non_zero(tmp_path, monkeypatch):
    flavor = wsl.detect(_osrelease(tmp_path, WSL1_KERNEL))
    lines, report = _doctor(tmp_path, flavor, monkeypatch)
    platform_index = next(i for i, line in enumerate(lines) if line.startswith("platform: "))
    assert lines[platform_index + 1] == f"host: {flavor.label}"
    assert lines[platform_index + 2] == flavor.refusal
    assert lines[platform_index + 3] == flavor.fix
    assert report["host_flavor"]["refused"] is True

    monkeypatch.setattr(platform_seam, "detect_host_flavor", lambda root=None: flavor)
    assert suitectl.main(["--root", str(tmp_path), "doctor"]) == 1
    assert suitectl.main(["--root", str(tmp_path), "doctor", "--json"]) == 1


# The un-stubbed chain below ends in `platform/linux/wsl.py`, which the seam only loads on a
# Linux host. Off Linux (MAC-021: this test failed on macOS since it was written) the same
# end-to-end path is covered by `test_doctor_off_linux_never_runs_the_wsl_probe` instead.
_LINUX_ONLY_SEAM = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Linux-only: the real seam reaches the WSL probe only on a Linux host "
           "(the off-Linux contract is test_doctor_off_linux_never_runs_the_wsl_probe)")


@_LINUX_ONLY_SEAM
def test_doctor_threads_the_real_checkout_root_into_the_drive_check(tmp_path, monkeypatch):
    """End-to-end wiring, with NO stub of the seam: manager -> factory -> wsl.detect.

    Only `read_osrelease` is faked (we are not on WSL) and `drvfs_warning` is spied on,
    so the root that reaches the drive check is the one `doctor` really resolved — the
    doc's `/mnt/c` troubleshooting entry describes behaviour that actually runs.
    """
    seen: list = []
    monkeypatch.setattr(wsl, "read_osrelease", lambda path=wsl.OSRELEASE: WSL2_KERNEL)
    monkeypatch.setattr(wsl, "drvfs_warning",
                        lambda root: seen.append(root) or "WARNING: spy fired")
    lines: list[str] = []
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    report = SuiteManager(config, output=lines.append).doctor()

    assert seen == [config.root]
    platform_index = next(i for i, line in enumerate(lines) if line.startswith("platform: "))
    assert lines[platform_index + 1].startswith("host: linux (WSL2 on Windows")
    assert lines[platform_index + 2] == "WARNING: spy fired"
    assert report["host_flavor"]["warnings"] == ["WARNING: spy fired"]
    # A misplaced checkout is operator-fixable, not a refusal: doctor still exits 0.
    assert report["host_flavor"]["refused"] is False
    assert suitectl.main(["--root", str(tmp_path), "doctor"]) == 0


@pytest.mark.skipif(sys.platform.startswith("linux"),
                    reason="off-Linux contract; on Linux the WSL probe is meant to run "
                           "(test_doctor_threads_the_real_checkout_root_into_the_drive_check)")
def test_doctor_off_linux_never_runs_the_wsl_probe(tmp_path, monkeypatch):
    """The macOS/Windows half of the test above, with the same NO-stub rule for the seam.

    A real `doctor` on a non-Linux host must not reach the WSL probe at all: no
    `/proc/sys/kernel/osrelease` read, no 9p drive check, no `host:` line, no
    `host_flavor` key — even when the (never consulted) kernel string would say WSL2.
    The two probe functions are replaced by tripwires that fail the test if they run.
    """
    def tripwire(*args, **kwargs):
        raise AssertionError("the Linux-only WSL probe ran on a non-Linux host")

    monkeypatch.setattr(wsl, "read_osrelease", tripwire)
    monkeypatch.setattr(wsl, "drvfs_warning", tripwire)
    lines: list[str] = []
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    report = SuiteManager(config, output=lines.append).doctor()

    assert "host_flavor" not in report
    assert any(line.startswith("platform: ") for line in lines)
    assert not any(line.startswith("host: ") for line in lines)
    assert not any("WSL" in line for line in lines)
    assert suitectl.main(["--root", str(tmp_path), "doctor"]) == 0


def test_plain_linux_doctor_exit_code_stays_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_seam, "detect_host_flavor", lambda root=None: None)
    assert suitectl.main(["--root", str(tmp_path), "doctor"]) == 0


def test_wsl2_doctor_does_not_fail_the_command(tmp_path, monkeypatch):
    """expected-ok-untested is not a failure: WSL2 is a supported *path*, untested here."""
    monkeypatch.setattr(
        platform_seam, "detect_host_flavor",
        lambda root=None: wsl.detect(_osrelease(tmp_path, WSL2_KERNEL)))
    assert suitectl.main(["--root", str(tmp_path), "doctor"]) == 0


def test_detection_is_never_reached_off_linux(monkeypatch):
    """Module-safety: the /proc probe lives in linux/ and must not run elsewhere."""
    platform_seam.current_os.cache_clear()
    try:
        monkeypatch.setattr(platform_seam.sys, "platform", "win32")
        assert platform_seam.detect_host_flavor() is None
        platform_seam.current_os.cache_clear()
        monkeypatch.setattr(platform_seam.sys, "platform", "darwin")
        assert platform_seam.detect_host_flavor() is None
    finally:
        platform_seam.current_os.cache_clear()

"""Regression checks for the Intel voice prerequisite, isolated from OS import gates."""
import subprocess
import sys

import pytest


@pytest.mark.parametrize("os_name,machine,version,tiers,refused", [
    ("darwin", "x86_64", (3, 14), ["voice"], True),
    ("darwin", "x86_64", (3, 13), ["voice"], False),
    ("darwin", "arm64", (3, 14), ["voice"], False),
    ("darwin", "x86_64", (3, 14), ["core"], False),
    ("linux", "x86_64", (3, 14), ["voice"], False),
])
def test_install_prerequisite_is_scoped_to_intel_mac_voice(os_name, machine, version, tiers, refused):
    # Run in a child so simulated platform imports cannot contaminate the
    # real-host import-isolation assertions in the same pytest session.
    code = f"""
import sys, platform
from suite_control import platform as seam
seam.current_os = lambda: {os_name!r}
platform.machine = lambda: {machine!r}
sys.version_info = {version!r}
checks = seam.installation_checks({tiers!r})
assert any(level == 'error' for level, message in checks) == {refused!r}, checks
if checks:
    assert 'Python 3.13' in checks[0][1]
if {os_name!r} == 'linux':
    assert not any(n.startswith('suite_control.platform.darwin') for n in sys.modules)
"""
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.parametrize("machine,openssl_dir,tiers,warned", [
    ("x86_64", "", ["core", "lab"], True),          # Intel, no OpenSSL named: say so up front
    ("x86_64", "/opt/openssl", ["lab"], False),    # OpenSSL named: the source build can work
    ("arm64", "", ["lab"], False),                  # Apple silicon installs from wheels
    ("x86_64", "", ["core"], False),                # lab not selected
])
def test_intel_mac_lab_warns_about_the_cryptography_source_build(machine, openssl_dir, tiers,
                                                                 warned):
    # Security audit 2026-11-14 (MAC-042): cryptography 50.0.0 has no Intel macOS wheel. The
    # check is a WARNING — an error would refuse the whole install, core's own upgrade included.
    code = f"""
import os, platform
from suite_control import platform as seam
seam.current_os = lambda: 'darwin'
platform.machine = lambda: {machine!r}
os.environ.pop('OPENSSL_DIR', None)
if {openssl_dir!r}:
    os.environ['OPENSSL_DIR'] = {openssl_dir!r}
checks = seam.installation_checks({tiers!r})
assert not any(level == 'error' for level, _ in checks), checks
lab = [m for level, m in checks if level == 'warn' and 'OPENSSL_DIR' in m]
assert bool(lab) == {warned!r}, checks
if lab:
    assert 'cryptography 50.0.0' in lab[0] and '.proxy-venv' in lab[0]
"""
    subprocess.run([sys.executable, "-c", code], check=True)

"""macOS-only installer prerequisites. Changed 2026-11-10; lab warning added 2026-11-14."""
from __future__ import annotations

import os
import platform
import sys


def installation_checks(tiers) -> list[tuple[str, str]]:
    tiers = set(tiers)
    intel = platform.machine() == "x86_64"
    checks: list[tuple[str, str]] = []
    if "voice" in tiers and intel and sys.version_info >= (3, 14):
        checks.append(("error", "Intel macOS voice requires Python 3.13: ONNX Runtime 1.23.2 "
                       "has no cp314 Intel wheel. Follow README macOS prerequisites, then "
                       "rerun ./install.sh; do not disable dependency checks."))
    # Security audit 2026-11-14 (MAC-042): the lab proxy pins cryptography 50.0.0, and no
    # cryptography >= 49 ships an Intel macOS wheel, so pip builds it from source; that build needs
    # an OpenSSL 3 named by OPENSSL_DIR. A WARNING, not an error: lab is optional and an error
    # would also stop the core tier's own security upgrade. Without it the lab build fails, the
    # tier is rolled back and the previous .proxy-venv (litellm 1.88.0 + cryptography 46.0.7,
    # both with advisories) is what stays — the operator must hear that before it happens.
    if "lab" in tiers and intel and not os.environ.get("OPENSSL_DIR"):
        checks.append(("warn", "Intel macOS lab tier: cryptography 50.0.0 has no Intel macOS "
                       "wheel, so pip builds it from source and needs an OpenSSL 3. Install one "
                       "(e.g. brew install openssl@3) and rerun with "
                       "OPENSSL_DIR=\"$(brew --prefix openssl@3)\" ./install.sh --tier lab. "
                       "Without OPENSSL_DIR the lab build fails and the PREVIOUS .proxy-venv "
                       "(older litellm/cryptography with known advisories) is kept; delete "
                       ".proxy-venv if you do not use the local proxy (local_llm/README.md)."))
    return checks

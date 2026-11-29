"""Linux desktop entry generation from the resolved checkout root.

XDG ``.desktop`` files are a freedesktop.org (Linux/BSD) concept — macOS uses
``.command``/``.app`` bundles and Windows uses ``.lnk``/``.bat``, so this moved out of
``suite_control/desktop.py`` into the Linux folder (train card W4, 2026-07-19). The
generation logic itself is unchanged; it is imported ONLY from
``suite_control/platform/__init__.py``, inside the Linux branch.
"""

from __future__ import annotations

from pathlib import Path

from ...ports import (
    DESKTOP_START,
    DESKTOP_START_NAME,
    DESKTOP_STOP,
    DESKTOP_STOP_NAME,
    OBSERVATORY_PORT,
    PTYD_PORT,
    SYSTEMD_SIDECAR_UNIT,
    assert_no_v1_ports,
)
from ..base import DesktopIntegration

# systemd --user units this checkout ships, as (template path relative to the checkout,
# installed unit filename). The template carries `@SUITE_ROOT@` where the checkout root
# belongs; a literal `%h/agent_observatory_clone` was wrong on any machine that does not
# keep the checkout directly under $HOME, which includes the one it was written for.
SYSTEMD_UNIT_TEMPLATES = (
    ("agent_observatory/voice/holo-stt-sidecar.service", SYSTEMD_SIDECAR_UNIT),
)
SUITE_ROOT_PLACEHOLDER = "@SUITE_ROOT@"


def _desktop_quote(path: Path) -> str:
    # Desktop Entry Exec quoting uses double quotes and backslash escaping.
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def generate_desktop_files(root: Path, output_dir: Path) -> list[Path]:
    root = root.resolve()
    output_dir = output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    python_entry = _desktop_quote(root / "suitectl.py")
    # V2-distinct basenames so a shared desktop dir never overwrites V1 launchers.
    entries = {
        DESKTOP_START: (
            DESKTOP_START_NAME,
            f"Open the V2 Agent Observatory dashboard (ptyd :{PTYD_PORT} + observatory :{OBSERVATORY_PORT})",
            "open",
            root / "assets" / "start_icon.jpg",
        ),
        DESKTOP_STOP: (
            DESKTOP_STOP_NAME,
            f"Stop the V2 Agent Observatory suite (ports {OBSERVATORY_PORT}/{PTYD_PORT} only)",
            "stop",
            root / "assets" / "stop_icon.jpg",
        ),
    }
    generated = []
    for filename, (name, comment, command, icon) in entries.items():
        target = output_dir / filename
        target.write_text(
            "[Desktop Entry]\nVersion=1.0\nType=Application\n"
            f"Name={name}\nComment={comment}\n"
            f"Exec=python3 {python_entry} {command}\n"
            f"Icon={icon}\nTerminal=false\nCategories=Development;Utility;\n",
            encoding="utf-8",
        )
        target.chmod(0o755)
        generated.append(target)
    return generated


def generate_systemd_units(root: Path, output_dir: Path) -> list[Path]:
    """Write each shipped ``--user`` unit with this checkout's real root substituted."""
    root = root.resolve()
    output_dir = output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    generated = []
    for relative, unit_name in SYSTEMD_UNIT_TEMPLATES:
        template = root / relative
        if not template.is_file():
            continue
        body = template.read_text(encoding="utf-8").replace(
            SUITE_ROOT_PLACEHOLDER, str(root))
        if SUITE_ROOT_PLACEHOLDER in body:      # pragma: no cover - defensive
            raise ValueError(f"{template} still holds {SUITE_ROOT_PLACEHOLDER}")
        # A unit is written once and then run by systemd forever; a V1 port baked into
        # one outlives every process that could refuse it later.
        assert_no_v1_ports([(f"{unit_name}", body, str(template))])
        target = output_dir / unit_name
        target.write_text(body, encoding="utf-8")
        generated.append(target)
    return generated


class LinuxDesktopIntegration(DesktopIntegration):
    name = "linux-xdg"
    supported = True

    def generate_entries(self, root: Path, output_dir: Path) -> list[Path]:
        return generate_desktop_files(root, output_dir)

    def generate_service_units(self, root: Path, output_dir: Path) -> list[Path]:
        return generate_systemd_units(root, output_dir)

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_every_test_run_draws_its_windows_offscreen_whatever_desktop_started_it():
    env = {key: value for key, value in os.environ.items() if key != "QT_QPA_PLATFORM"}
    env["WAYLAND_DISPLAY"] = "wayland-1"
    read = "import conftest\nfrom PySide6.QtWidgets import QApplication\nprint(QApplication([]).platformName())"
    said = subprocess.run(
        [sys.executable, "-c", read], cwd=Path(__file__).parent, env=env, capture_output=True, text=True, timeout=120
    )
    assert (said.returncode, said.stdout) == (0, "offscreen\n"), said.stderr

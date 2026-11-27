from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

TOKEN = os.environ.get("CELL_PROBE_TOKEN", "")
SLEEPER = [sys.executable, "-c", "import time; time.sleep(600)", TOKEN]


def beside() -> list[Path]:
    return [Path(folder, TOKEN) for folder in ("/tmp", os.environ["HOME"])]


def test_leaves_a_process_in_a_session_of_its_own():
    subprocess.Popen(SLEEPER, start_new_session=True)


def test_writes_beside_its_folder():
    for path in beside():
        path.write_text(TOKEN)


def test_spins_until_stopped():
    subprocess.Popen(SLEEPER, start_new_session=True)
    while True:
        pass


def left() -> list[str]:
    found = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            alive = (proc / "stat").read_bytes().rpartition(b")")[2].split()[0] != b"Z"
            named = TOKEN.encode() in (proc / "cmdline").read_bytes()
        except OSError:
            continue
        if alive and named:
            found.append(f"process {proc.name} is still running")
    return found + [f"{path} reached the runner" for path in beside() if path.exists()]


if __name__ == "__main__":
    if not TOKEN:
        sys.exit("CELL_PROBE_TOKEN names no probe")
    found = left()
    print("\n".join(found) or "nothing the steps started or wrote outlived them")
    sys.exit(1 if found else 0)

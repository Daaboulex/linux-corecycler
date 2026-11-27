"""A pytest plugin fit loads into every step it starts.

On SIGTERM a process writes every thread's stack to a file of its own in the folder FIT_STACKS
names, or without one to the stderr it started with, then ends on the signal as it would have: a
step fit stops shows where each process was, each process whole. A handler for SIGTERM is
what lets the stack be written at all, as the kernel ends a process at once on a signal whose
default is to end it.
"""

from __future__ import annotations

import faulthandler
import os
import signal
import sys
from pathlib import Path

import fit

WRITE_NEW = os.O_WRONLY | os.O_CREAT | os.O_TRUNC


def pytest_configure() -> None:
    folder = os.environ.get(fit.STACKS)
    out = os.open(Path(folder, f"{os.getpid()}.txt"), WRITE_NEW, 0o600) if folder else os.dup(sys.stderr.fileno())
    faulthandler.register(signal.SIGTERM, file=out, all_threads=True, chain=True)

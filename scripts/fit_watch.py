"""A pytest plugin fit loads into every step it starts.

On SIGTERM a process writes every thread's stack to the stderr it started with, then ends on the
signal as it would have: a step fit stops shows where each process was. A handler for SIGTERM is
what lets the stack be written at all, as the kernel ends a process at once on a signal whose
default is to end it.
"""

from __future__ import annotations

import faulthandler
import os
import signal
import sys


def pytest_configure() -> None:
    faulthandler.register(signal.SIGTERM, file=os.dup(sys.stderr.fileno()), all_threads=True, chain=True)

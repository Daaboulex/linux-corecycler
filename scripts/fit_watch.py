"""A pytest plugin fit loads into every step it starts.

On SIGTERM a process writes every thread's stack to a file of its own in the folder FIT_STACKS
names, or without one to the stderr it started with, then ends on the signal as it would have: a
step fit stops shows where each process was, each process whole. A handler for SIGTERM is
what lets the stack be written at all, as the kernel ends a process at once on a signal whose
default is to end it.

With FIT_CPU_RECORD naming a folder, each process writes there the CPU time each of its tests used,
with every process the test started. With FIT_CPU_BUDGET naming a JSON file of CPU seconds per
test, a test that uses more than its seconds writes every thread's stack to that same file and ends
its process: a test spinning in a loop fails at the same work however busy the machine is.
"""

from __future__ import annotations

import faulthandler
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import fit
import pytest

WRITE_NEW = os.O_WRONLY | os.O_CREAT | os.O_TRUNC


class Watch:
    def __init__(self, budgets: dict[str, float], out: int) -> None:
        self.budgets = budgets
        self.out = out
        self.test: tuple[str, float, float] | None = None
        self.used: dict[str, float] = {}

    def begin(self, test: str) -> float:
        start = fit.tree_cpu(os.getpid())
        allowed = self.budgets.get(test)
        self.test = None if allowed is None else (test, start, allowed)
        return start

    def end(self, test: str, start: float) -> None:
        self.test = None
        self.used[test] = fit.tree_cpu(os.getpid()) - start

    def over(self) -> str | None:
        running = self.test
        if running is None:
            return None
        test, start, allowed = running
        used = fit.tree_cpu(os.getpid()) - start
        return f"\n{test} {fit.OVER}: {used:.1f} s of CPU, {allowed:.1f} s allowed\n" if used > allowed else None

    def report(self, said: str) -> None:
        os.write(self.out, said.encode())
        faulthandler.dump_traceback(file=self.out, all_threads=True)

    def watch(self) -> None:
        while (said := self.over()) is None:
            time.sleep(fit.READ_EVERY_S)
        self.report(said)
        os._exit(pytest.ExitCode.TESTS_FAILED)


WATCH = pytest.StashKey[Watch]()


def pytest_configure(config: pytest.Config) -> None:
    folder = os.environ.get(fit.STACKS)
    out = os.open(Path(folder, f"{os.getpid()}.txt"), WRITE_NEW, 0o600) if folder else os.dup(sys.stderr.fileno())
    faulthandler.register(signal.SIGTERM, file=out, all_threads=True, chain=True)
    budget = os.environ.get(fit.BUDGET)
    watch = Watch(json.loads(Path(budget).read_text()) if budget else {}, out)
    config.stash[WATCH] = watch
    threading.Thread(target=watch.watch, daemon=True).start()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> object:
    watch = item.config.stash[WATCH]
    start = watch.begin(item.nodeid)
    try:
        return (yield)
    finally:
        watch.end(item.nodeid, start)


def pytest_unconfigure(config: pytest.Config) -> None:
    folder = os.environ.get(fit.RECORD)
    if folder:
        Path(folder, f"{os.getpid()}.json").write_text(json.dumps(config.stash[WATCH].used))

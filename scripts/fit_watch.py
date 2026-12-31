"""A pytest plugin fit loads into every step it starts.

On SIGTERM a process writes every thread's stack to a file of its own in the folder FIT_STACKS
names, or without one to the stderr it started with, then ends on the signal as it would have: a
step fit stops shows where each process was, each process whole. A handler for SIGTERM is
what lets the stack be written at all, as the kernel ends a process at once on a signal whose
default is to end it.

With FIT_CPU_RECORD naming a folder, each process writes there the CPU time each of its tests used,
with every process the test started, and the most memory one of those processes held while it ran:
its own exactly, another's as long as it lived for half a second. It writes them as its session
finishes, since a worker that has said it is done may be ended before it does anything more.

A worker that dies in the middle of the run is named with the exit it ended on, a negative one being the
signal that ended it.

With FIT_CPU_BUDGET naming a JSON file of CPU seconds per test, a test that uses more than its
seconds writes every thread's stack to that same file and ends its process: a test spinning in a
loop fails at the same work however busy the machine is. A test whose processes do no work for as
long as fit takes to call a step stuck ends its process the same way, named, whatever the other
workers do.
"""

from __future__ import annotations

import faulthandler
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

import fit
import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

    from xdist.workermanage import WorkerController

WRITE_NEW = os.O_WRONLY | os.O_CREAT | os.O_TRUNC


class Watch:
    def __init__(self, budgets: dict[str, float], out: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.budgets = budgets
        self.out = out
        self.clock = clock
        self.test: tuple[str, float, float | None, fit.Quiet] | None = None
        self.used: dict[str, float] = {}
        self.held: defaultdict[str, int] = defaultdict(int)

    def begin(self, test: str) -> float:
        fit.forget_peak()
        start = fit.tree_cpu(os.getpid())
        self.test = (test, start, self.budgets.get(test), fit.Quiet(self.clock()))
        return start

    def end(self, test: str, start: float) -> None:
        self.test = None
        self.used[test] = fit.tree_cpu(os.getpid()) - start
        self.hold(test)

    def hold(self, test: str) -> None:
        self.held[test] = max(self.held[test], fit.peak_mb(os.getpid()))

    def over(self) -> str | None:
        running = self.test
        if running is None:
            return None
        test, start, allowed, quiet = running
        self.hold(test)
        used = fit.tree_cpu(os.getpid()) - start
        if allowed is not None and used > allowed:
            return f"\n{test} {fit.OVER}: {used:.1f} s of CPU, {allowed:.1f} s allowed\n"
        if quiet.stuck(self.clock(), fit.tree_times(os.getpid())):
            share, window = fit.IDLE_SHARE, fit.IDLE_S
            return f"\n{test} {fit.STILL}: its processes used under {share:.0%} of one CPU for {window:.0f} s\n"
        return None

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


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: WorkerController, error: object | None) -> None:
    if error is None:
        return
    try:
        ended = f"ended with exit {node.gateway._io.popen.wait(fit.GRACE_S)}"
    except subprocess.TimeoutExpired:
        ended = f"let go of the run and was still alive {fit.GRACE_S:.0f} s later"
    print(f"\n{node.gateway.id} {ended}", file=sys.stderr, flush=True)


def pytest_sessionfinish(session: pytest.Session) -> None:
    folder = os.environ.get(fit.RECORD)
    if folder:
        watch = session.config.stash[WATCH]
        Path(folder, f"{os.getpid()}.json").write_text(json.dumps({"cpu": watch.used, "mb": watch.held}))

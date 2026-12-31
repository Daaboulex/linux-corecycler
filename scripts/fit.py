#!/usr/bin/env python3
"""Run pytest on as many workers as the cores and the free memory allow, decided again at every step.

Before a step it takes the cores and half of the memory free above a floor of a tenth of the
memory, divided by the largest worker seen so far. The other half is left for programs that
grow while the step runs, since a step stopped for memory starts again from its first test.
While the step runs it reads free memory twice a second; when free memory falls under the floor
it stops the step, waits for room and runs the step again, smaller. The memory is the host's or
the tightest memory.max or memory.high of the cgroup fit runs in and every cgroup above it up
to the cgroup2 mount its mountinfo names, and free memory is the least that the host or any
such limit leaves, a cgroup's use counted without its page cache, which the kernel takes back
before it kills. A cgroup2 mount another mount hides is not one fit can reach: inside a cell
/sys is empty, and the host's memory is all fit can read. fit reads this itself rather than
through the app's memory budget, so it never loads the source it may be running mutants of.
A step stopped that way gives no verdict, whoever took the memory, until one of its processes held
more than twice what was measured before and at least half of the room: that one took it, and the
step fails. Every worker runs at a low priority, so other work keeps the CPU, and is marked first
to kill.

A step whose processes together take longer than a minute to use 1% of a minute of CPU waits on
something that never comes, and is stopped as stuck: load from other work slows a process but never
takes it that low. Only CPU time a process gains counts, so a process that ends or leaves the tree
never reads as a step at rest. The same rule holds for each test alone: workers each waiting on
something that never comes look busy together, so a test whose own processes stay that low ends
its process, named. Every step loads the fit_watch plugin, with which every pytest
process writes every thread's stack to a file of its own when it is stopped or goes over its
CPU budget, and fit adds each such file whole to the output, so a step stopped as stuck or past
its time shows where each process was.

A step started outside a cell runs in one (scripts/cell.py): its own PID namespace, the root
read-only and only its folder and the ones it is given writable, nothing reached through the
user's or groups' rights. fit then signals only processes inside the cell and ends the step by
killing the cell, so the kernel ends every process the step started, in any session. A step
started inside a cell, as fit's own tests start them, runs in that cell as it is.

--grant names what a probe run may reach (scripts/cell.py). A run given tools takes the lock every
heavy test tool takes, and refuses while another holds it, and runs on one worker, so a tools probe
never runs beside a tuning session or another probe.

fit exits 0 when the tests pass, 1 when they fail, 3 when memory never had room for one worker and
4 when a tools probe finds the lock held.

    python3 scripts/fit.py -- -q -m "not slow" tests/test_cli.py
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import cell

FLOOR_SHARE = 0.10
ROOM_SHARE = 0.5
FIRST_PEAK_MB = 1024
READ_EVERY_S = 0.5
NICE = 10
GRACE_S = 5.0
STOPS_AT_ONE = 3
RUNAWAY_FACTOR = 10
BLAME_FACTOR = 2
SIGNAL_BASE = 128
ENDED = "the test run ended with exit"
WAIT_SAY_S = 60.0
LOCKED_AS = "corecycler-tests"
HELD = 4
CRASHED = ("node down", "replacing crashed worker")
IDLE_S = 60.0
IDLE_SHARE = 0.01
TICKS = os.sysconf("SC_CLK_TCK")
WATCH = "fit_watch"
STACKS = "FIT_STACKS"
RECORD = "FIT_CPU_RECORD"
BUDGET = "FIT_CPU_BUDGET"
OVER = "went over its CPU budget"
STUCK = "the test selection was stuck"
STILL = "did no work"
LIMITS = ("memory.max", "memory.high")
MIB = 1024 * 1024

learned_peak_mb: int | None = None


class Starved(RuntimeError):
    pass


def meminfo(text: str) -> dict[str, int]:
    return {key: int(value.split()[0]) // 1024 for key, value in (line.split(":", 1) for line in text.splitlines())}


def floor_mb(info: dict[str, int]) -> int:
    return int(info["MemTotal"] * FLOOR_SHARE)


def workers(info: dict[str, int], cores: int, peak_mb: int, most: int | None = None) -> int:
    room = int((info["MemAvailable"] - floor_mb(info)) * ROOM_SHARE) // max(peak_mb, 1)
    count = max(1, min(cores, room))
    return count if most is None else min(count, most)


def _limit(path: Path) -> str:
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return "max"


def _room_mb(above: Path, limit: int) -> tuple[int, int]:
    stat = dict(line.split() for line in (above / "memory.stat").read_text().splitlines())
    used = int((above / "memory.current").read_text()) - int(stat["inactive_file"]) - int(stat["active_file"])
    return limit // MIB, max(0, (limit - used) // MIB)


def _mount(proc: Path) -> Path | None:
    for line in (proc / "self" / "mountinfo").read_text().splitlines():
        fields, _, kind = line.partition(" - ")
        device, point = fields.split()[2], Path(fields.split()[4])
        if (
            kind.split()[0] == "cgroup2"
            and point.is_dir()
            and point.stat().st_dev == os.makedev(*map(int, device.split(":")))
        ):
            return point
    return None


def _caps_mb(mount: Path, own: str) -> list[tuple[int, int]]:
    node = mount / own.strip("/")
    if not node.is_dir():
        raise FileNotFoundError(f"fit's cgroup {own} is not under the cgroup2 mount {mount}")
    return [
        _room_mb(above, int(text))
        for above in (node, *node.parents)[: len(node.relative_to(mount).parts) + 1]
        for name in LIMITS
        if (text := _limit(above / name)) != "max"
    ]


def _memory(proc: Path = Path("/proc")) -> dict[str, int]:
    info = meminfo((proc / "meminfo").read_text())
    mount = _mount(proc)
    entries = (line.split(":", 2) for line in (proc / "self" / "cgroup").read_text().splitlines())
    caps = [] if mount is None else [cap for number, _, own in entries if number == "0" for cap in _caps_mb(mount, own)]
    return {
        **info,
        "MemTotal": min([info["MemTotal"], *(total for total, _ in caps)]),
        "MemAvailable": min([info["MemAvailable"], *(room for _, room in caps)]),
    }


def _read_unpatched(path: str) -> bytes:
    with io.FileIO(path) as handle:
        return handle.readall()


def _oom_kills() -> int:
    counts = dict(line.split() for line in _read_unpatched("/proc/vmstat").splitlines())
    return int(counts.get(b"oom_kill", 0))


def _tree(pid: int) -> list[int]:
    found, todo = [], [pid]
    while todo:
        current = todo.pop()
        found.append(current)
        try:
            tasks = os.listdir(f"/proc/{current}/task")
        except OSError:
            continue
        for task in tasks:
            try:
                todo.extend(int(child) for child in _read_unpatched(f"/proc/{current}/task/{task}/children").split())
            except OSError:
                continue
    return found


def cpu_seconds(stat: bytes) -> float:
    return sum(int(field) for field in stat.rpartition(b")")[2].split()[11:15]) / TICKS


def _cpu(pids: list[int]) -> dict[int, float]:
    found = {}
    for pid in pids:
        with contextlib.suppress(OSError):
            found[pid] = cpu_seconds(_read_unpatched(f"/proc/{pid}/stat"))
    return found


def tree_cpu(pid: int) -> float:
    return sum(_cpu(_tree(pid)).values())


def tree_times(pid: int) -> dict[int, float]:
    return _cpu(_tree(pid))


def gained(seen: dict[int, float], now: dict[int, float]) -> float:
    return sum(max(0.0, used - seen.get(pid, 0.0)) for pid, used in now.items())


class Quiet:
    def __init__(self, since: float) -> None:
        self.since, self.work, self.seen = since, 0.0, {}

    def stuck(self, now: float, cpu: dict[int, float]) -> bool:
        self.work += gained(self.seen, cpu)
        self.seen = cpu
        if self.work >= IDLE_SHARE * IDLE_S:
            self.since, self.work = now, 0.0
        return now - self.since >= IDLE_S


def _status(pid: int) -> bytes:
    return _read_unpatched(f"/proc/{pid}/status")


def _memory_mb(pid: int, field: bytes) -> int:
    try:
        status = _status(pid)
    except OSError:
        return 0
    return next((int(line.split()[1]) // 1024 for line in status.splitlines() if line.startswith(field)), 0)


def _rss_mb(pid: int) -> int:
    return _memory_mb(pid, b"VmRSS:")


def peak_mb(pid: int) -> int:
    """The most one process, of pid and all it started, has held since it started or forgot its peak."""
    return max(_memory_mb(found, b"VmHWM:") for found in _tree(pid))


def forget_peak() -> None:
    with io.FileIO("/proc/self/clear_refs", "w") as resets:
        resets.write(b"5")


def _yield() -> None:
    Path("/proc/self/oom_score_adj").write_text("1000")
    os.nice(NICE)


def _say(text: str) -> None:
    print(f"fit: {text}", file=sys.stderr, flush=True)


def _watched(env: dict | None) -> dict:
    given = dict(os.environ if env is None else env)
    given["PYTHONPATH"] = os.pathsep.join(filter(None, (str(Path(__file__).parent), given.get("PYTHONPATH"))))
    return given


def nested(status: bytes) -> bool:
    line = next(line for line in status.splitlines() if line.startswith(b"NSpid:"))
    levels = line.split()[1:]
    return len(levels) > 1 and levels[-1] != b"1"


def _inside(pids: list[int]) -> list[int]:
    found = []
    for pid in pids:
        with contextlib.suppress(OSError):
            if nested(_status(pid)):
                found.append(pid)
    return found


def _stop(child: subprocess.Popen, celled: bool) -> None:
    if celled:
        for pid in _inside(_tree(child.pid)):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
    else:
        os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(GRACE_S)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def _step(
    cmd: list[str],
    cwd: Path,
    env: dict | None,
    timeout: int,
    sink,
    limit_mb: int | None = None,
    writable: tuple[Path, ...] = (),
    grants: tuple[str, ...] = (),
) -> tuple[str, int | None, int, int]:
    started = time.monotonic()
    given = dict(os.environ if env is None else env)
    celled = cell.INSIDE not in given
    with tempfile.TemporaryDirectory(prefix="fit-stacks-") as stacks:
        given[STACKS] = stacks
        child = subprocess.Popen(
            cell.command(cmd, given, [cwd, *writable, Path(stacks)], grants) if celled else cmd,
            cwd=cwd,
            env=given,
            stdout=sink,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            preexec_fn=_yield,
        )
        kind, peak, lowest = _watch(child, started, timeout, limit_mb)
        if kind != "done":
            _stop(child, celled)
        for written in sorted(Path(stacks).iterdir()):
            text = written.read_text()
            if text:
                sink.write(f"\n{text}")
    if kind != "done":
        return kind, None, peak, lowest
    info = _memory()
    return "done", child.returncode, peak, info["MemAvailable"] if lowest is None else lowest


def _watch(child: subprocess.Popen, started: float, timeout: int, limit_mb: int | None) -> tuple[str, int, int]:
    peak, lowest = 0, None
    quiet = Quiet(started)
    while child.poll() is None:
        info = _memory()
        lowest = info["MemAvailable"] if lowest is None else min(lowest, info["MemAvailable"])
        pids = _tree(child.pid)
        peak = max(peak, *(_rss_mb(pid) for pid in pids))
        if limit_mb is not None and peak > limit_mb:
            return "outgrew", peak, lowest
        if info["MemAvailable"] < floor_mb(info):
            return "short", peak, lowest
        now = time.monotonic()
        if quiet.stuck(now, _cpu(pids)):
            return "stuck", peak, lowest
        if now - started > timeout:
            return "late", peak, lowest
        time.sleep(READ_EVERY_S)
    return "done", peak, lowest


def _room(peak_mb: int) -> dict[str, int]:
    waited = 0.0
    while True:
        info = _memory()
        if info["MemAvailable"] - floor_mb(info) >= peak_mb:
            return info
        if waited % WAIT_SAY_S == 0:
            _say(f"waiting: {info['MemAvailable']} MiB free, a worker needs {peak_mb} MiB above the floor")
        time.sleep(READ_EVERY_S)
        waited += READ_EVERY_S


def run(
    args: list[str],
    timeout: int,
    cwd: Path,
    env: dict | None = None,
    most: int | None = None,
    writable: tuple[Path, ...] = (),
    grants: tuple[str, ...] = (),
    need_mb: int | None = None,
) -> tuple[bool, str]:
    """Whether the tests pass, and what they printed. need_mb is what one process of these tests is known to hold;
    without it the largest worker of the runs before sizes the step, and this run teaches the next."""
    global learned_peak_mb
    known = learned_peak_mb if need_mb is None else need_mb
    seen = known
    stops_at_one = 0
    while True:
        per_worker = FIRST_PEAK_MB if seen is None else seen
        info = _room(per_worker)
        room = info["MemAvailable"] - floor_mb(info)
        count = workers(info, os.cpu_count() or 1, per_worker, most)
        _say(
            f"{count} workers: {info['MemAvailable']} MiB free, the floor {floor_mb(info)} MiB,"
            f" {per_worker} MiB per worker"
        )
        kills = _oom_kills()
        spread = ["-n", str(count), "--dist", "worksteal"] if count > 1 else []
        limit = None if known is None else RUNAWAY_FACTOR * known
        with tempfile.TemporaryFile("w+") as sink:
            kind, code, peak, lowest = _step(
                [sys.executable, "-m", "pytest", "-p", WATCH, *spread, *args],
                cwd,
                _watched(env),
                timeout,
                sink,
                limit,
                writable,
                grants,
            )
            sink.seek(0)
            output = sink.read()
        if kind == "outgrew":
            return False, output + (
                f"\nthe test selection outgrew its memory: one worker held {peak} MiB,"
                f" over {RUNAWAY_FACTOR} times the {known} MiB measured"
            )
        low = lowest < 2 * floor_mb(info)
        killed = code is not None and not 0 <= code <= SIGNAL_BASE
        crashed = code != 0 and any(mark in output for mark in CRASHED) and OVER not in output
        short = kind == "short" or (kind == "done" and (killed or crashed) and (low or _oom_kills() > kills))
        if short and 2 * peak >= room and known is not None and peak > BLAME_FACTOR * known:
            return False, output + f"\nthe test selection outgrew its memory: one worker held {peak} MiB of {room} MiB"
        seen = peak if seen is None else max(seen, peak)
        if need_mb is None:
            learned_peak_mb = seen
        if kind == "late":
            return False, output + f"\nthe test selection did not finish within {timeout} s"
        if kind == "stuck":
            return False, output + f"\n{STUCK}: its processes used under {IDLE_SHARE:.0%} of one CPU for {IDLE_S:.0f} s"
        if not short:
            return code == 0, f"{output}\n{ENDED} {code}, before pytest could report" if killed else output
        fell = f"free memory fell to {lowest} MiB, the floor is {floor_mb(info)} MiB"
        _say(f"stopped at {count} workers: {fell if low else 'the kernel killed a process for lack of memory'}")
        if count == 1:
            stops_at_one += 1
            if stops_at_one == STOPS_AT_ONE:
                raise Starved(f"stopped {STOPS_AT_ONE} times at one worker: free memory stays under the floor")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--grant", action="append", default=[], choices=sorted(cell.GRANTS))
    parser.add_argument("--most", type=int, help="the most workers the step starts")
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    if options.most is not None and options.most < 1:
        parser.error("--most needs at least one worker")
    args = options.pytest_args[1:] if options.pytest_args[:1] == ["--"] else options.pytest_args
    grants = tuple(options.grant)
    with contextlib.ExitStack() as held:
        if "tools" in grants:
            sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
            from corecycler.engine.heavy_test_lock import HeavyTestRefused, take_heavy_test_lock

            try:
                held.enter_context(take_heavy_test_lock(LOCKED_AS))
            except HeavyTestRefused as refused:
                _say(f"{refused}, and a tools probe runs only alone")
                return HELD
        try:
            passed, output = run(
                args, options.timeout, Path.cwd(), most=1 if "tools" in grants else options.most, grants=grants
            )
        except Starved as starved:
            _say(str(starved))
            return 3
    print(output, end="")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

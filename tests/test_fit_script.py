from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from corecycler.engine import heavy_test_lock
from tests._heavy_lock import GPU_LINE, held_by_another_tool, holder_seen_by_another_tool, said_by

SCRIPT = Path(__file__).parent.parent / "scripts" / "fit.py"
_spec = importlib.util.spec_from_file_location("fit", SCRIPT)
fit = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = fit
_spec.loader.exec_module(fit)
_watch_spec = importlib.util.spec_from_file_location("fit_watch", SCRIPT.parent / "fit_watch.py")
fit_watch = importlib.util.module_from_spec(_watch_spec)
_watch_spec.loader.exec_module(fit_watch)

ROOMY = {"MemTotal": 32000, "MemAvailable": 30000}


@pytest.fixture(autouse=True)
def _runs_start_without_the_runner_s_folders(monkeypatch):
    for name in (fit.STACKS, fit.BUDGET, fit.RECORD):
        monkeypatch.delenv(name, raising=False)


def test_the_meminfo_text_reads_in_mib():
    text = "MemTotal:       32548096 kB\nMemAvailable:   14486592 kB\nHugePages_Total:       0\n"
    assert fit.meminfo(text) == {"MemTotal": 31785, "MemAvailable": 14147, "HugePages_Total": 0}


GIB = 1024**3
HOST = "MemTotal:       67108864 kB\nMemAvailable:   58720256 kB\n"
OWN = "0::/app.slice/run.service\n"


def machine(tmp_path, own, nodes, mounted=True, device=None):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "meminfo").write_text(HOST)
    (proc / "self" / "cgroup").write_text(own)
    cgroups = tmp_path / "cgroup"
    for node, files in nodes.items():
        (cgroups / node).mkdir(parents=True, exist_ok=True)
        for name, value in files.items():
            (cgroups / node / name).write_text(f"{value}\n")
    number = tmp_path.stat().st_dev
    holding = f"{os.major(number)}:{os.minor(number)}"
    mounts = ["22 1 0:21 / /proc rw,nosuid - proc proc rw", f"23 1 {holding} / {tmp_path} rw - tmpfs none rw"]
    if mounted:
        mounts.append(f"29 55 {device or holding} / {cgroups} rw,nosuid shared:16 - cgroup2 none rw,nsdelegate")
    (proc / "self" / "mountinfo").write_text("\n".join(mounts) + "\n")
    return proc


def charged(limit_name, limit, current, inactive, active=0):
    stat = f"anon 1\ninactive_file {inactive}\nactive_file {active}"
    return {limit_name: limit, "memory.current": current, "memory.stat": stat}


@pytest.mark.parametrize(
    ("nodes", "expected"),
    [
        ({"app.slice/run.service": charged("memory.max", 16 * GIB, 10 * GIB, 2 * GIB)}, (16384, 8192)),
        ({"app.slice/run.service": charged("memory.max", 16 * GIB, 10 * GIB, GIB, 3 * GIB)}, (16384, 10240)),
        (
            {
                "app.slice": charged("memory.high", 12 * GIB, 11 * GIB, 0),
                "app.slice/run.service": charged("memory.max", 16 * GIB, 3 * GIB, 0),
            },
            (12288, 1024),
        ),
        (
            {
                "app.slice": charged("memory.max", 12 * GIB, 11 * GIB, 0),
                "app.slice/run.service": charged("memory.high", 8 * GIB, 3 * GIB, 0),
            },
            (8192, 1024),
        ),
        (
            {
                "app.slice": charged("memory.max", 12 * GIB, 4 * GIB, 0),
                "app.slice/run.service": charged("memory.high", 8 * GIB, 3 * GIB, 0),
            },
            (8192, 5120),
        ),
        ({"app.slice/run.service": charged("memory.high", 8 * GIB, 9 * GIB, 0)}, (8192, 0)),
        ({"app.slice/run.service": charged("memory.max", 100 * GIB, GIB, 0)}, (65536, 57344)),
    ],
)
def test_the_free_memory_is_what_the_tightest_cgroup_limit_above_fit_leaves(tmp_path, nodes, expected):
    memory = fit._memory(machine(tmp_path, OWN, nodes))
    assert (memory["MemTotal"], memory["MemAvailable"]) == expected


def test_a_cgroup_path_holding_a_colon_is_read_whole(tmp_path):
    unit = "app.slice/dbus-:1.2-org.example.Daemon@0.service"
    memory = fit._memory(machine(tmp_path, f"0::/{unit}\n", {unit: charged("memory.max", 8 * GIB, GIB, 0)}))
    assert (memory["MemTotal"], memory["MemAvailable"]) == (8192, 7168)


@pytest.mark.parametrize(
    ("own", "nodes", "mounted"),
    [
        (OWN, {"app.slice/run.service": {}}, True),
        (OWN, {"app.slice/run.service": {"memory.max": "max", "memory.high": "max"}}, True),
        (OWN, {"app.slice/run.service": {}, "other.slice": charged("memory.max", GIB, GIB, 0)}, True),
        (OWN, {"app.slice/run.service": {}, "..": charged("memory.max", GIB, GIB, 0)}, True),
        ("0::/\n", {"other.slice": charged("memory.max", GIB, GIB, 0)}, True),
        ("1:memory:/app.slice/run.service\n", {"app.slice/run.service": charged("memory.max", 8 * GIB, GIB, 0)}, True),
        (OWN, {"app.slice/run.service": charged("memory.max", 8 * GIB, GIB, 0)}, False),
    ],
)
def test_without_a_cgroup_limit_above_fit_the_free_memory_is_the_host_s(tmp_path, own, nodes, mounted):
    assert fit._memory(machine(tmp_path, own, nodes, mounted)) == {"MemTotal": 65536, "MemAvailable": 57344}


@pytest.mark.parametrize("nodes", [{}, {"app.slice/run.service": charged("memory.max", 8 * GIB, GIB, 0)}])
def test_a_cgroup2_mount_another_mount_hides_is_not_read(tmp_path, nodes):
    assert fit._memory(machine(tmp_path, OWN, nodes, device="0:0")) == {"MemTotal": 65536, "MemAvailable": 57344}


def test_a_cgroup_missing_under_the_mount_is_an_error_not_a_missing_limit(tmp_path):
    with pytest.raises(FileNotFoundError, match="/app.slice/run.service is not under the cgroup2 mount"):
        fit._memory(machine(tmp_path, OWN, {"other.slice": charged("memory.max", GIB, GIB, 0)}))


def test_a_garbled_cgroup_limit_is_an_error_not_a_missing_limit(tmp_path):
    proc = machine(tmp_path, "0::/run.service\n", {"run.service": charged("memory.max", "lots", GIB, 0)})
    with pytest.raises(ValueError, match="lots"):
        fit._memory(proc)


HOLDS_MEMORY_UNDER_A_CUT_NAME = """
import sys, time
with open("/proc/self/comm", "wb") as comm:
    comm.write(b"\\xe2\\x82x) R 1 2")
held = bytearray(64 * 1024 * 1024)
held[::4096] = b"x" * len(held[::4096])
print(flush=True)
time.sleep(30)
"""


def test_the_memory_of_a_process_whose_name_is_not_utf8_is_read():
    child = subprocess.Popen([sys.executable, "-c", HOLDS_MEMORY_UNDER_A_CUT_NAME], stdout=subprocess.PIPE)
    try:
        child.stdout.readline()
        assert Path(f"/proc/{child.pid}/comm").read_bytes() == b"\xe2\x82x) R 1 2\n"
        held = fit._rss_mb(child.pid)
    finally:
        child.kill()
        child.wait()
    assert held >= 64, held


@pytest.mark.parametrize(
    ("available", "most", "expected"),
    [(20000, None, 2), (60000, None, 7), (100000, None, 10), (3000, None, 1), (5000, None, 1), (20000, 1, 1)],
)
def test_the_workers_take_half_of_the_memory_above_the_floor_so_other_programs_can_grow(available, most, expected):
    assert fit.workers({"MemTotal": 32000, "MemAvailable": available}, 10, 4000, most) == expected


def scripted(monkeypatch, steps):
    calls = []

    def step(cmd, cwd, env, timeout, sink, limit, writable, grants):
        kind, code, peak, lowest, text = steps[len(calls)]
        calls.append(cmd)
        sink.write(text)
        return kind, code, peak, lowest

    monkeypatch.setattr(fit, "_step", step)
    monkeypatch.setattr(fit, "_room", lambda peak: ROOMY)
    monkeypatch.setattr(fit, "learned_peak_mb", 4000)
    monkeypatch.setattr(fit, "_oom_kills", lambda: 13)
    monkeypatch.setattr(fit.os, "cpu_count", lambda: 10)
    return calls


def spread(cmd):
    return int(cmd[cmd.index("-n") + 1]) if "-n" in cmd else 1


def test_a_step_stopped_for_memory_gives_no_verdict_and_runs_again_sized_to_the_peak_it_saw(monkeypatch, tmp_path):
    calls = scripted(monkeypatch, [("short", None, 9000, 2000, "partial"), ("done", 0, 3000, 20000, "1 passed")])
    assert fit.run(["t.py"], 60, tmp_path) == (True, "1 passed")
    assert [spread(cmd) for cmd in calls] == [3, 1]


def test_a_run_a_signal_ended_says_so_and_pytest_s_own_verdicts_stand_as_they_are(monkeypatch, tmp_path):
    ends = [(137, "."), (129, "."), (-1, "."), (128, "own code"), (5, "no tests ran"), (1, "1 failed")]
    scripted(monkeypatch, [("done", code, 3000, 20000, text) for code, text in ends])
    said = [fit.run(["t.py"], 60, tmp_path) for _ in ends]
    assert said == [
        (False, ".\nthe test run ended with exit 137, before pytest could report"),
        (False, ".\nthe test run ended with exit 129, before pytest could report"),
        (False, ".\nthe test run ended with exit -1, before pytest could report"),
        (False, "own code"),
        (False, "no tests ran"),
        (False, "1 failed"),
    ]


SHORT_LINE = 2 * fit.floor_mb(ROOMY)
FELL = "free memory fell to {} MiB, the floor is 3200 MiB"
OOM = "the kernel killed a process for lack of memory"


@pytest.mark.parametrize(
    ("code", "text", "lowest", "oom", "said"),
    [
        (1, "[gw2] node down: Not properly terminated", SHORT_LINE - 1, 0, FELL.format(SHORT_LINE - 1)),
        (1, "replacing crashed worker gw2", SHORT_LINE - 1, 0, FELL.format(SHORT_LINE - 1)),
        (1, "[gw2] node down: Not properly terminated", SHORT_LINE, 0, None),
        (1, "[gw2] node down: Not properly terminated", SHORT_LINE, 1, OOM),
        (1, "1 failed", SHORT_LINE - 1, 1, None),
        (0, "[gw2] node down: Not properly terminated\n1 passed", SHORT_LINE - 1, 1, None),
        (137, ".", SHORT_LINE - 1, 0, FELL.format(SHORT_LINE - 1)),
        (-9, ".", SHORT_LINE, 1, OOM),
        (-9, ".", SHORT_LINE, 0, None),
    ],
)
def test_a_crashed_worker_or_a_killed_run_counts_as_a_memory_stop_only_when_memory_ran_short(
    monkeypatch, tmp_path, capsys, code, text, lowest, oom, said
):
    crashed = ("done", code, 3000, lowest, text)
    calls = scripted(monkeypatch, [crashed, ("done", 0, 3000, 20000, "1 passed")])
    kills = iter((13, 13 + oom, 13 + oom, 13 + oom))
    monkeypatch.setattr(fit, "_oom_kills", lambda: next(kills))
    passed, _ = fit.run(["t.py"], 60, tmp_path)
    assert (passed, len(calls)) == (said is not None or code == 0, 1 if said is None else 2)
    stops = [line for line in capsys.readouterr().err.splitlines() if "stopped" in line]
    assert stops == ([] if said is None else [f"fit: stopped at 3 workers: {said}"])


def test_the_kernel_s_count_of_processes_killed_for_lack_of_memory_is_read_and_is_0_where_it_keeps_none(monkeypatch):
    read = []
    vmstat = b"nr_free_pages 7\noom_kill_disable 4\noom_kill 13\ndrop_pagecache 2\n"
    monkeypatch.setattr(fit, "_read_unpatched", lambda path: read.append(path) or vmstat)
    assert (fit._oom_kills(), read) == (13, ["/proc/vmstat"])
    vmstat = b"nr_free_pages 7\n"
    assert fit._oom_kills() == 0


def test_a_process_with_no_memory_of_its_own_left_counts_as_none(monkeypatch):
    monkeypatch.setattr(fit, "_tree", lambda pid: [pid])
    monkeypatch.setattr(fit, "_status", lambda pid: b"Name:\tx\nState:\tZ (zombie)\n")
    assert (fit.peak_mb(7), fit._rss_mb(7)) == (0, 0)


def test_a_worker_ended_over_its_cpu_budget_is_a_verdict_even_when_memory_ran_short(monkeypatch, tmp_path):
    over = f"[gw2] node down: Not properly terminated\nt.py::x {fit.OVER}: 12.0 s of CPU, 11.0 s allowed"
    calls = scripted(monkeypatch, [("done", 1, 3000, 5000, over), ("done", 0, 3000, 20000, "1 passed")])
    assert fit.run(["t.py"], 60, tmp_path)[0] is False
    assert len(calls) == 1


@pytest.mark.parametrize("ended", [("short", None), ("done", -9)])
def test_a_worker_that_takes_half_the_room_by_itself_fails_the_step_without_a_rerun(monkeypatch, tmp_path, ended):
    calls = scripted(monkeypatch, [(*ended, 13400, 2000, "partial")])
    passed, output = fit.run(["t.py"], 60, tmp_path)
    assert (passed, len(calls), fit.learned_peak_mb) == (False, 1, 4000)
    assert output.endswith("the test selection outgrew its memory: one worker held 13400 MiB of 26800 MiB")


@pytest.mark.parametrize(
    ("ended", "said"),
    [
        (("late", None, 13400, 2000, "[gw2] node down"), (False, "the test selection did not finish within 60 s")),
        (("done", 0, 13400, 20000, "1 passed"), (True, "1 passed")),
    ],
    ids=["out of time", "passed"],
)
def test_a_large_worker_is_blamed_only_for_a_step_that_memory_stopped(monkeypatch, tmp_path, ended, said):
    calls = scripted(monkeypatch, [ended])
    passed, output = fit.run(["t.py"], 60, tmp_path)
    assert (passed, output.splitlines()[-1], len(calls)) == (*said, 1)


TAKES_THE_LOCK = """
import sys
sys.path.append({scripts!r})
import fit
sys.path[:0] = {first!r}
fit.run = lambda *_args, **_kwargs: (True, "")
sys.argv = ["fit.py", "--grant", "tools", "--", "t.py"]
sys.exit(fit.main())
"""


@pytest.mark.parametrize("another", [False, True], ids=["alone", "beside another corecycler"])
def test_the_script_finds_the_app_s_lock_code_by_itself(tmp_path, another):
    if another:
        engine = tmp_path / "corecycler" / "engine"
        engine.mkdir(parents=True)
        for package in (engine.parent, engine):
            (package / "__init__.py").touch()
        (engine / "heavy_test_lock.py").write_text("raise ImportError('the lock of another corecycler')")
    asked = TAKES_THE_LOCK.format(scripts=str(SCRIPT.parent), first=[str(tmp_path)])
    ran = subprocess.run([sys.executable, "-E", "-c", asked], capture_output=True, text=True, cwd="/")
    assert ran.returncode in (0, fit.HELD), ran.stderr


@pytest.mark.parametrize(
    ("measured", "held", "verdict"),
    [(4000, 8000, (True, 2)), (4000, 8001, (False, 1)), (None, 13400, (True, 2))],
)
def test_low_memory_is_blamed_on_a_worker_only_past_twice_what_was_measured_before(
    monkeypatch, tmp_path, measured, held, verdict
):
    calls = scripted(monkeypatch, [("short", None, held, 2000, "partial"), ("done", 0, 3000, 20000, "1 passed")])
    monkeypatch.setattr(fit, "learned_peak_mb", measured)
    monkeypatch.setattr(fit, "_room", lambda peak: {"MemTotal": 32000, "MemAvailable": 15200})
    passed, _ = fit.run(["t.py"], 60, tmp_path)
    assert (passed, len(calls)) == verdict


def test_a_step_told_what_its_tests_hold_is_sized_and_limited_by_that_and_teaches_nothing(monkeypatch, tmp_path):
    calls = scripted(monkeypatch, [("short", None, 3500, 2000, ""), ("done", 0, 900, 20000, "1 passed")])
    rooms, limits, step = [], [], fit._step
    monkeypatch.setattr(fit, "_step", lambda *given: limits.append(given[5]) or step(*given))
    monkeypatch.setattr(fit, "_room", lambda peak: rooms.append(peak) or ROOMY)
    assert fit.run(["t.py"], 60, tmp_path, need_mb=800) == (True, "1 passed")
    assert [spread(cmd) for cmd in calls] == [10, 3]
    assert (rooms, limits, fit.learned_peak_mb) == ([800, 3500], [8000, 8000], 4000)


def test_a_worker_past_ten_times_the_measured_peak_fails_its_step_at_once_and_teaches_nothing(monkeypatch, tmp_path):
    calls = scripted(monkeypatch, [("outgrew", None, 41000, 20000, "partial")])
    passed, output = fit.run(["t.py"], 60, tmp_path)
    assert (passed, len(calls), fit.learned_peak_mb) == (False, 1, 4000)
    assert output.endswith("one worker held 41000 MiB, over 10 times the 4000 MiB measured")


@pytest.mark.parametrize(("limit", "kind"), [(50, "outgrew"), (None, "done")])
def test_a_real_worker_over_its_limit_is_stopped_before_it_finishes(monkeypatch, tmp_path, limit, kind):
    monkeypatch.setattr(fit, "_memory", lambda: ROOMY)
    hog = [sys.executable, "-c", "import time; held = bytearray(300 * 1024 * 1024); time.sleep(3)"]
    with tempfile.TemporaryFile("w+") as sink:
        assert fit._step(hog, tmp_path, None, 60, sink, limit)[0] == kind


def test_the_first_measured_peak_replaces_the_starting_guess_and_later_ones_only_raise_it(monkeypatch, tmp_path):
    calls = scripted(monkeypatch, [("done", 0, 1000, 20000, "")] + [("done", 0, 500, 20000, "")] * 2)
    monkeypatch.setattr(fit, "learned_peak_mb", None)
    monkeypatch.setattr(fit, "FIRST_PEAK_MB", 4096)
    for _ in range(3):
        fit.run(["t.py"], 60, tmp_path)
    assert [spread(cmd) for cmd in calls] == [3, 10, 10]
    assert fit.learned_peak_mb == 1000


def test_three_stops_at_one_worker_fail_by_name_with_no_verdict(monkeypatch, tmp_path):
    calls = scripted(monkeypatch, [("short", None, 3000, 100, "")] * 3)
    with pytest.raises(fit.Starved, match="stopped 3 times at one worker"):
        fit.run(["t.py"], 60, tmp_path, most=1)
    assert len(calls) == 3


def test_a_run_starved_of_memory_exits_3_and_says_why(monkeypatch, capsys):
    def starved(*args, **kwargs):
        raise fit.Starved("stopped 3 times at one worker")

    monkeypatch.setattr(fit, "run", starved)
    monkeypatch.setattr(sys, "argv", ["fit.py", "--", "t.py"])
    assert fit.main() == 3
    assert capsys.readouterr() == ("", "fit: stopped 3 times at one worker\n")


@pytest.mark.parametrize(("argv", "most"), [(["--most", "1"], 1), ([], None), (["--most", "4", "--grant", "tools"], 1)])
def test_a_step_starts_at_most_the_workers_it_is_given(monkeypatch, tmp_path, argv, most):
    asked = []
    monkeypatch.setattr(fit, "run", lambda *args, **kwargs: asked.append(kwargs["most"]) or (True, ""))
    monkeypatch.setattr(heavy_test_lock, "heavy_test_lock_path", lambda uid: tmp_path / "heavy.lock")
    monkeypatch.setattr(sys, "argv", ["fit.py", *argv, "--", "t.py"])
    assert (fit.main(), asked) == (0, [most])


def test_a_tools_probe_holds_the_shared_lock_under_its_own_line_for_its_whole_run_and_no_other_run_does(
    monkeypatch, tmp_path
):
    lock = tmp_path / "heavy.lock"
    monkeypatch.setattr(heavy_test_lock, "heavy_test_lock_path", lambda uid: lock)
    seen = []
    monkeypatch.setattr(
        fit, "run", lambda *_args, **_kwargs: seen.append(holder_seen_by_another_tool(lock)) or (True, "")
    )
    for argv in (["--grant", "tools"], []):
        monkeypatch.setattr(sys, "argv", ["fit.py", *argv, "--", "t.py"])
        assert fit.main() == 0
        assert holder_seen_by_another_tool(lock) is None
    line, free = seen
    assert said_by(line)[:2] == ("corecycler-tests", os.getpid())
    assert free is None


def test_a_tools_probe_beside_another_heavy_test_starts_nothing_and_names_its_holder(monkeypatch, tmp_path, capsys):
    lock = tmp_path / "heavy.lock"
    monkeypatch.setattr(heavy_test_lock, "heavy_test_lock_path", lambda uid: lock)
    monkeypatch.setattr(fit, "run", lambda *_args, **_kwargs: pytest.fail("a step was started"))
    monkeypatch.setattr(sys, "argv", ["fit.py", "--grant", "tools", "--", "t.py"])
    with held_by_another_tool(lock, f"{GPU_LINE}\n".encode()):
        assert fit.main() == fit.HELD
    assert capsys.readouterr().err == (
        f"fit: another heavy test holds the shared lock: {GPU_LINE}, and a tools probe runs only alone\n"
    )


def test_a_step_given_no_worker_is_refused(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["fit.py", "--most", "0", "--", "t.py"])
    with pytest.raises(SystemExit):
        fit.main()
    assert "--most needs at least one worker" in capsys.readouterr().err


def test_a_step_past_its_time_fails_with_its_output_and_the_reason(monkeypatch, tmp_path):
    scripted(monkeypatch, [("late", None, 3000, 20000, "partial")])
    assert fit.run(["t.py"], 60, tmp_path) == (False, "partial\nthe test selection did not finish within 60 s")


def test_waiting_for_room_says_why_once_and_returns_when_a_worker_fits(monkeypatch, capsys):
    readings = iter([{"MemTotal": 32000, "MemAvailable": 5000}] * 2 + [{"MemTotal": 32000, "MemAvailable": 9000}])
    monkeypatch.setattr(fit, "_memory", lambda: next(readings))
    monkeypatch.setattr(fit.time, "sleep", lambda seconds: None)
    assert fit._room(4000)["MemAvailable"] == 9000
    assert capsys.readouterr().err.count("fit: waiting: 5000 MiB free") == 1


def grandchild_pid(tmp_path):
    marker = tmp_path / "pid"
    inner = f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    return marker, [sys.executable, "-c", f"import subprocess, sys; subprocess.run([sys.executable, '-c', {inner!r}])"]


@pytest.mark.parametrize(("available", "timeout", "kind"), [(1000, 60, "short"), (30000, 1, "late")])
def test_a_stopped_step_takes_its_whole_process_group_with_it(monkeypatch, tmp_path, available, timeout, kind):
    marker, cmd = grandchild_pid(tmp_path)
    monkeypatch.setattr(
        fit, "_memory", lambda: {"MemTotal": 32000, "MemAvailable": available if marker.exists() else 30000}
    )
    started = time.monotonic()
    with tempfile.TemporaryFile("w+") as sink:
        result = fit._step(cmd, tmp_path, None, timeout, sink)
    assert result[0:2] == (kind, None)
    assert time.monotonic() - started < timeout + fit.GRACE_S + 5
    for _ in range(40):
        if not marker.exists() or not Path(f"/proc/{marker.read_text()}").exists():
            break
        time.sleep(0.05)
    assert not Path(f"/proc/{marker.read_text()}").exists()


def test_a_real_step_runs_its_workers_low_and_first_to_kill_and_returns_pytest_s_verdict(monkeypatch, tmp_path):
    monkeypatch.setattr(fit, "learned_peak_mb", 64)
    adj = (
        "import os\nfrom pathlib import Path\n\n\n"
        "def test_adj():\n    assert Path('/proc/self/oom_score_adj').read_text() == '1000\\n'\n"
        f"    assert os.nice(0) == {min(19, os.nice(0) + fit.NICE)}\n"
    )
    (tmp_path / "test_adj.py").write_text(adj)
    (tmp_path / "test_red.py").write_text("def test_red():\n    assert 1 == 2\n")
    assert fit.run(["-q", "-p", "no:cacheprovider", "test_adj.py"], 120, tmp_path, most=1)[0] is True
    passed, output = fit.run(["-q", "-p", "no:cacheprovider", "test_red.py"], 120, tmp_path, most=1)
    assert (passed, "assert 1 == 2" in output) == (False, True)


def test_the_cpu_time_of_a_process_is_read_after_its_name_whatever_the_name_holds():
    stat = b"42 (a) b (c) S 1 42 42 0 -1 4194560 100 0 0 0 250 50 30 20 20 0 1 0 100 0 0"
    assert fit.cpu_seconds(stat) == 350 / fit.TICKS


def stepped(monkeypatch, tmp_path, source, timeout, env=None):
    monkeypatch.setattr(fit, "learned_peak_mb", 64)
    (tmp_path / "test_x.py").write_text(source)
    started = time.monotonic()
    passed, output = fit.run(["-q", "-p", "no:cacheprovider", "test_x.py"], timeout, tmp_path, env, most=1)
    return passed, output, time.monotonic() - started


WAITS = (
    "import threading\n\n\ndef side(event):\n    event.wait()\n\n\ndef test_wait():\n"
    "    event = threading.Event()\n    threading.Thread(target=side, args=(event,), daemon=True).start()\n"
    "    event.wait()\n"
)
SPINS = "def test_spin():\n    while True:\n        pass\n"


def test_a_step_whose_processes_stop_using_cpu_is_stopped_as_stuck_and_shows_where_it_waited(monkeypatch, tmp_path):
    monkeypatch.setattr(fit, "IDLE_S", 2.0)
    passed, output, took = stepped(monkeypatch, tmp_path, WAITS, 120)
    assert passed is False
    assert output.endswith(f"\n{fit.STUCK}: its processes used under 1% of one CPU for 2 s")
    assert ", line 11 in test_wait" in output
    assert ", line 5 in side" in output
    assert took < 60


def test_the_watch_reads_the_machine_however_a_test_patches_how_files_are_read(monkeypatch):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        monkeypatch.setattr(Path, "read_text", lambda self, *args, **kwargs: "\U0008e19b")
        monkeypatch.setattr(Path, "read_bytes", lambda self: b"x")
        tree = fit._tree(os.getpid())
        used = fit.tree_cpu(os.getpid())
        peak = fit.peak_mb(os.getpid())
    finally:
        monkeypatch.undo()
        child.kill()
        child.wait()
    assert (child.pid in tree, used > 0, peak > 0) == (True, True, True)


def test_a_process_gone_before_its_tree_is_read_is_the_whole_tree():
    gone = 1 << 23
    assert fit._tree(gone) == [gone]


def test_only_the_cpu_time_a_process_gains_counts_as_work():
    assert fit.gained({1: 2.0, 2: 5.0}, {1: 3.5, 3: 1.0}) == 2.5
    assert fit.gained({1: 5.0}, {1: 4.0}) == 0.0


def clocked(monkeypatch, tmp_path, times, readings, timeout):
    monkeypatch.setattr(fit, "IDLE_S", 10.0)
    monkeypatch.setattr(fit, "IDLE_SHARE", 0.1)
    monkeypatch.setattr(fit, "_memory", lambda: ROOMY)
    clock = iter(times)
    monkeypatch.setattr(fit, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda seconds: None))
    read = []
    monkeypatch.setattr(fit, "_cpu", lambda pids: read.append(pids) or readings[len(read) - 1])
    with tempfile.TemporaryFile("w+") as sink:
        kind = fit._step([sys.executable, "-c", "import time; time.sleep(60)"], tmp_path, None, timeout, sink)[0]
    return kind, len(read)


def test_a_quiet_spell_starts_when_a_share_of_work_was_last_reached_and_ends_on_the_second(monkeypatch, tmp_path):
    times = [0.0, 12.0, 17.0, 22.0, 27.0]
    readings = [{1: 1.0}, {1: 1.0, 2: 0.5}, {1: 1.0}, {1: 1.0}]
    assert clocked(monkeypatch, tmp_path, times, readings, 1000) == ("stuck", 3)


def test_a_step_is_late_only_once_past_its_time_not_on_it(monkeypatch, tmp_path):
    times = [0.0, 30.0, 31.0]
    readings = [{1: 1.0}, {1: 2.0}]
    assert clocked(monkeypatch, tmp_path, times, readings, 30) == ("late", 2)


def test_a_step_that_keeps_using_cpu_is_not_stuck_however_long_it_takes(monkeypatch, tmp_path):
    monkeypatch.setattr(fit, "IDLE_S", 1.0)
    busy = (
        "import time\n\n\ndef test_busy():\n    end = time.process_time() + 4\n"
        "    while time.process_time() < end:\n        pass\n"
    )
    passed, output, _ = stepped(monkeypatch, tmp_path, busy, 120)
    assert passed is True, output


def test_a_step_past_its_time_shows_where_each_process_was(monkeypatch, tmp_path):
    spinning = tmp_path / "spinning"
    monkeypatch.setattr(fit, "IDLE_S", 7200.0)
    real = time.monotonic
    monkeypatch.setattr(fit.time, "monotonic", lambda: real() + (3600 if spinning.exists() else 0))
    spins = (
        f"from pathlib import Path\n\n\ndef test_spin():\n    Path({str(spinning)!r}).touch()\n"
        "    while True:\n        pass\n"
    )
    passed, output, _ = stepped(monkeypatch, tmp_path, spins, 60)
    assert passed is False
    assert " in test_spin\n" in output
    assert output.endswith("\nthe test selection did not finish within 60 s")


def test_a_step_keeps_the_python_path_it_was_given_behind_the_folder_of_its_plugin(monkeypatch, tmp_path):
    given = os.pathsep.join(filter(None, ("/given", os.environ.get("PYTHONPATH"))))
    reads = (
        "import os\n\n\ndef test_path():\n"
        f"    assert os.environ['PYTHONPATH'].split(os.pathsep)[:2] == [{str(Path(fit.__file__).parent)!r}, '/given']\n"
    )
    passed, output, _ = stepped(monkeypatch, tmp_path, reads, 120, {**os.environ, "PYTHONPATH": given})
    assert passed is True, output


def test_a_stopped_pytest_writes_where_it_was_and_ends_on_the_signal_it_was_stopped_with(tmp_path):
    spinning = tmp_path / "spinning"
    (tmp_path / "test_x.py").write_text(
        f"from pathlib import Path\n\n\ndef test_spin():\n    Path({str(spinning)!r}).touch()\n"
        "    while True:\n        pass\n"
    )
    cmd = [sys.executable, "-m", "pytest", "-p", fit.WATCH, "-q", "-p", "no:cacheprovider", "test_x.py"]
    with tempfile.TemporaryFile("w+") as sink:
        child = subprocess.Popen(cmd, cwd=tmp_path, env=fit._watched(None), stdout=sink, stderr=subprocess.STDOUT)
        try:
            while not spinning.exists() and child.poll() is None:
                time.sleep(0.05)
            child.send_signal(signal.SIGTERM)
            child.wait(60)
        finally:
            child.kill()
            child.wait()
        sink.seek(0)
        written = sink.read()
    assert child.returncode == -signal.SIGTERM
    assert " in test_spin\n" in written


@pytest.mark.parametrize(
    ("dies", "ended"),
    [
        ("os.kill(os.getpid(), signal.SIGKILL)", "gw0 ended with exit -9"),
        ("os._exit(7)", "gw0 ended with exit 7"),
        ("os.close(3), os.close(4), time.sleep(600)", "gw0 let go of the run and was still alive 1 s later"),
    ],
    ids=["a signal", "an exit", "still alive"],
)
def test_a_worker_that_dies_in_the_middle_of_a_run_is_named_with_the_exit_it_ended_on(tmp_path, dies, ended):
    (tmp_path / "conftest.py").write_text("import fit\nfit.GRACE_S = 1.0\n")
    (tmp_path / "test_x.py").write_text(f"import os\nimport signal\nimport time\n\n\ndef test_dies():\n    {dies}\n")
    cmd = [sys.executable, "-m", "pytest", "-p", fit.WATCH, "-q", "-p", "no:cacheprovider", "-n", "1"]
    ran = subprocess.run(
        [*cmd, "--max-worker-restart", "0", "test_x.py"],
        cwd=tmp_path,
        env=fit._watched(None),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ran.returncode == 1, ran.stdout
    assert ended in ran.stderr.splitlines()


def budgeted(tmp_path, seconds):
    budget = tmp_path / "budget.json"
    budget.write_text(json.dumps(seconds))
    return {**os.environ, fit.BUDGET: str(budget)}


def test_a_test_over_its_cpu_budget_ends_its_run_as_failed_and_shows_where_it_spun(tmp_path):
    (tmp_path / "test_x.py").write_text(SPINS)
    env = fit._watched(budgeted(tmp_path, {"test_x.py::test_spin": 0.5}))
    cmd = [sys.executable, "-m", "pytest", "-p", fit.WATCH, "-q", "-p", "no:cacheprovider", "test_x.py"]
    ran = subprocess.run(cmd, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    output = ran.stdout.decode()
    assert ran.returncode == pytest.ExitCode.TESTS_FAILED, output
    assert f"test_x.py::test_spin {fit.OVER}: " in output
    assert " in test_spin\n" in output


def watched(monkeypatch, budgets):
    reading = [0.0]
    monkeypatch.setattr(fit, "tree_cpu", lambda pid: reading[0])
    return fit_watch.Watch(budgets, 2), reading


def test_the_budget_watch_holds_no_test_before_one_begins_after_it_ends_or_for_one_without_a_budget(monkeypatch):
    watch, reading = watched(monkeypatch, {"a": 1.0})
    reading[0] = 50.0
    assert watch.over() is None
    start = watch.begin("b")
    reading[0] = 60.0
    assert watch.over() is None
    watch.end("b", start)
    start = watch.begin("a")
    watch.end("a", start)
    reading[0] = 70.0
    assert watch.over() is None
    assert watch.used == {"b": 10.0, "a": 0.0}


def test_a_test_is_over_its_budget_only_past_the_cpu_it_used_since_it_began_not_on_it(monkeypatch):
    watch, reading = watched(monkeypatch, {"a": 1.0})
    reading[0] = 2.0
    watch.begin("a")
    reading[0] = 3.0
    assert watch.over() is None
    reading[0] = 3.5
    assert watch.over() == f"\na {fit.OVER}: 1.5 s of CPU, 1.0 s allowed\n"


def test_a_test_whose_own_processes_do_no_work_for_the_idle_window_is_named_and_work_starts_a_new_window(
    monkeypatch,
):
    now, times = [0.0], [{1: 0.0}]
    monkeypatch.setattr(fit, "tree_cpu", lambda pid: 0.0)
    monkeypatch.setattr(fit, "tree_times", lambda pid: times[0])
    watch = fit_watch.Watch({}, 2, lambda: now[0])
    enough = fit.IDLE_SHARE * fit.IDLE_S
    watch.begin("a")
    assert watch.over() is None
    now[0], times[0] = 20.0, {1: enough / 2, 2: 0.0}
    assert watch.over() is None
    now[0], times[0] = 30.0, {2: enough / 2}
    assert watch.over() is None
    now[0] = 30.0 + fit.IDLE_S - 0.5
    assert watch.over() is None
    now[0] = 30.0 + fit.IDLE_S
    assert watch.over() == f"\na {fit.STILL}: its processes used under 1% of one CPU for 60 s\n"
    watch.end("a", 0.0)
    assert watch.over() is None


def test_a_test_over_its_budget_that_also_did_no_work_for_the_idle_window_is_named_over_its_budget(monkeypatch):
    now, reading = [0.0], [0.0]
    monkeypatch.setattr(fit, "tree_cpu", lambda pid: reading[0])
    monkeypatch.setattr(fit, "tree_times", lambda pid: {1: 0.0})
    watch = fit_watch.Watch({"a": 1.0}, 2, lambda: now[0])
    watch.begin("a")
    now[0], reading[0] = fit.IDLE_S, 2.0
    assert watch.over() == f"\na {fit.OVER}: 2.0 s of CPU, 1.0 s allowed\n"


def test_each_test_s_cpu_time_is_on_disk_before_its_worker_says_it_is_done(monkeypatch, tmp_path):
    (tmp_path / "conftest.py").write_text(
        "import os, signal\n\nimport pytest\n\n\n@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_unconfigure(config):\n    os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    (tmp_path / "test_x.py").write_text("def test_one():\n    pass\n")
    folder = tmp_path / "cpu"
    folder.mkdir()
    cmd = [sys.executable, "-m", "pytest", "-p", fit.WATCH, "-q", "-p", "no:cacheprovider", "test_x.py"]
    env = {**fit._watched(None), fit.RECORD: str(folder)}
    ran = subprocess.run(cmd, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    assert ran.returncode == -signal.SIGKILL, ran.stdout.decode()
    [record] = folder.glob("*.json")
    assert set(json.loads(record.read_text())["cpu"]) == {"test_x.py::test_one"}


def test_a_test_that_waits_on_what_never_comes_ends_its_run_named_while_the_selection_still_looks_busy(tmp_path):
    (tmp_path / "conftest.py").write_text("import fit\n\nfit.IDLE_S = 2.0\n")
    (tmp_path / "test_x.py").write_text("import threading\n\n\ndef test_wait():\n    threading.Event().wait()\n")
    cmd = [sys.executable, "-m", "pytest", "-p", fit.WATCH, "-q", "-p", "no:cacheprovider", "test_x.py"]
    ran = subprocess.run(
        cmd, cwd=tmp_path, env=fit._watched(None), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300
    )
    output = ran.stdout.decode()
    assert ran.returncode == pytest.ExitCode.TESTS_FAILED, output
    assert f"test_x.py::test_wait {fit.STILL}: its processes used under 1% of one CPU for 2 s\n" in output


def test_the_cpu_a_test_spends_in_a_process_it_started_counts_against_its_budget(monkeypatch, tmp_path):
    env = budgeted(tmp_path, {"test_x.py::test_child": 0.5})
    child = (
        "import subprocess\nimport sys\n\n\ndef test_child():\n"
        "    spins = 'import time\\nend = time.process_time() + 20\\nwhile time.process_time() < end: pass'\n"
        "    subprocess.run([sys.executable, '-c', spins])\n"
    )
    passed, output, took = stepped(monkeypatch, tmp_path, child, 120, env)
    assert passed is False
    assert f"test_x.py::test_child {fit.OVER}: " in output
    assert took < 60


def test_a_test_the_budget_does_not_name_runs_unbounded_and_one_within_its_budget_passes(monkeypatch, tmp_path):
    busy = (
        "import time\n\n\ndef burn():\n    end = time.process_time() + 1.5\n"
        "    while time.process_time() < end:\n        pass\n\n\n"
        "def test_named():\n    burn()\n\n\ndef test_unnamed():\n    burn()\n"
    )
    env = budgeted(tmp_path, {"test_x.py::test_named": 3.0})
    passed, output, _ = stepped(monkeypatch, tmp_path, busy, 120, env)
    assert passed is True, output


def test_the_peak_of_a_tree_is_the_most_any_one_of_its_processes_ever_held_not_what_one_holds_now(monkeypatch):
    peaks = {7: 5, 8: 900, 9: 30}
    monkeypatch.setattr(fit, "_tree", lambda pid: [pid, 8, 9])
    monkeypatch.setattr(fit, "_status", lambda pid: f"VmHWM:\t{peaks[pid] * 1024} kB\nVmRSS:\t4096 kB\n".encode())
    assert fit.peak_mb(7) == 900


def test_a_forgotten_peak_starts_again_from_what_the_process_holds_now():
    held = bytearray(300 << 20)
    held[::4096] = b"x" * len(held[::4096])
    then = fit._rss_mb(os.getpid())
    del held
    before = fit.peak_mb(os.getpid())
    fit.forget_peak()
    after = fit.peak_mb(os.getpid())
    assert (before > then - 10, after < then - 250) == (True, True), (then, before, after)


def test_a_test_s_memory_is_the_most_one_of_its_processes_held_while_it_ran_never_what_the_one_before_held(
    monkeypatch,
):
    now, own, child = 100, [700], [0]
    monkeypatch.setattr(fit, "forget_peak", lambda: own.__setitem__(0, now))
    monkeypatch.setattr(fit, "peak_mb", lambda pid: max(own[0], child[0]))
    watch, _ = watched(monkeypatch, {})
    for test, its_child, itself in (("a", 900, 300), ("b", 0, 400), ("c", 0, 0)):
        start = watch.begin(test)
        child[0] = its_child
        assert watch.over() is None
        child[0], own[0] = 0, max(own[0], itself)
        watch.end(test, start)
    assert watch.held == {"a": 900, "b": 400, "c": now}


def test_each_test_s_cpu_time_with_its_children_s_is_recorded_when_asked(monkeypatch, tmp_path):
    folder = tmp_path / "record"
    folder.mkdir()
    tests = (
        "import subprocess\nimport sys\n\n\ndef test_child():\n"
        "    subprocess.run([sys.executable, '-c', 'import time\\nheld = bytearray(400 << 20)\\n"
        'end = time.process_time() + 1.5\\nwhile time.process_time() < end:\\n    held[::4096] = b"x" * 102400\'])'
        "\n\n\ndef test_idle():\n    pass\n"
    )
    passed, output, _ = stepped(monkeypatch, tmp_path, tests, 120, {**os.environ, fit.RECORD: str(folder)})
    assert passed is True, output
    (part,) = folder.glob("*.json")
    recorded = json.loads(part.read_text())
    child, idle = "test_x.py::test_child", "test_x.py::test_idle"
    assert recorded["cpu"][child] > 1.4 > recorded["cpu"][idle]
    assert recorded["mb"][child] >= 400 > recorded["mb"][idle] > 0


def test_a_step_that_ends_by_itself_adds_each_stack_file_with_something_in_it(monkeypatch, tmp_path):
    monkeypatch.setattr(fit, "_memory", lambda: ROOMY)
    writes = (
        "import os\nfrom pathlib import Path\nprint('head', flush=True)\n"
        f"stacks = os.environ[{fit.STACKS!r}]\nPath(stacks, '7.txt').write_text('tail')\n"
        "Path(stacks, '8.txt').touch()\n"
    )
    with tempfile.TemporaryFile("w+") as sink:
        assert fit._step([sys.executable, "-c", writes], tmp_path, None, 60, sink)[0:2] == ("done", 0)
        sink.seek(0)
        assert sink.read() == "head\n\ntail"


def test_a_test_over_its_budget_reports_the_reason_then_every_thread_s_stack(monkeypatch):
    reads, writes = os.pipe()
    try:
        said = "\na went over its CPU budget: 2.0 s of CPU, 1.0 s allowed\n"
        side = threading.Thread(target=fit_watch.Watch({}, writes).report, args=(said,))
        side.start()
        side.join()
        os.close(writes)
        said = b"".join(iter(lambda: os.read(reads, 65536), b"")).decode()
    finally:
        os.close(reads)
    assert said.startswith("\na went over its CPU budget: 2.0 s of CPU, 1.0 s allowed\n")
    assert " in test_a_test_over_its_budget_reports_the_reason_then_every_thread_s_stack\n" in said

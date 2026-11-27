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
    ("available", "most", "expected"), [(20000, None, 4), (60000, None, 10), (3000, None, 1), (20000, 1, 1)]
)
def test_the_worker_count_follows_the_cores_and_the_memory_above_the_floor(available, most, expected):
    assert fit.workers({"MemTotal": 32000, "MemAvailable": available}, 10, 4000, most) == expected


def scripted(monkeypatch, steps):
    calls = []

    def step(cmd, cwd, env, timeout, sink, limit, writable):
        kind, code, peak, lowest, text = steps[len(calls)]
        calls.append(cmd)
        sink.write(text)
        return kind, code, peak, lowest

    monkeypatch.setattr(fit, "_step", step)
    monkeypatch.setattr(fit, "_room", lambda peak: ROOMY)
    monkeypatch.setattr(fit, "learned_peak_mb", 4000)
    monkeypatch.setattr(fit.os, "cpu_count", lambda: 10)
    return calls


def spread(cmd):
    return int(cmd[cmd.index("-n") + 1]) if "-n" in cmd else 1


def test_a_step_stopped_for_memory_gives_no_verdict_and_runs_again_sized_to_the_peak_it_saw(monkeypatch, tmp_path):
    calls = scripted(monkeypatch, [("short", None, 9000, 2000, "partial"), ("done", 0, 3000, 20000, "1 passed")])
    assert fit.run(["t.py"], 60, tmp_path) == (True, "1 passed")
    assert [spread(cmd) for cmd in calls] == [6, 2]


SHORT_LINE = 2 * fit.floor_mb(ROOMY)


@pytest.mark.parametrize(
    ("code", "text", "lowest", "runs", "verdict"),
    [
        (1, "[gw2] node down: Not properly terminated", SHORT_LINE - 1, 2, True),
        (1, "replacing crashed worker gw2", SHORT_LINE - 1, 2, True),
        (1, "[gw2] node down: Not properly terminated", SHORT_LINE, 1, False),
        (1, "1 failed", SHORT_LINE - 1, 1, False),
        (0, "[gw2] node down: Not properly terminated\n1 passed", SHORT_LINE - 1, 1, True),
    ],
)
def test_a_crashed_worker_counts_as_a_memory_stop_only_when_memory_ran_short(
    monkeypatch, tmp_path, code, text, lowest, runs, verdict
):
    crashed = ("done", code, 3000, lowest, text)
    calls = scripted(monkeypatch, [crashed, ("done", 0, 3000, 20000, "1 passed")])
    assert fit.run(["t.py"], 60, tmp_path)[0] is verdict
    assert len(calls) == runs


def test_a_worker_ended_over_its_cpu_budget_is_a_verdict_even_when_memory_ran_short(monkeypatch, tmp_path):
    over = f"[gw2] node down: Not properly terminated\nt.py::x {fit.OVER}: 12.0 s of CPU, 11.0 s allowed"
    calls = scripted(monkeypatch, [("done", 1, 3000, 5000, over), ("done", 0, 3000, 20000, "1 passed")])
    assert fit.run(["t.py"], 60, tmp_path)[0] is False
    assert len(calls) == 1


def test_a_worker_that_takes_half_the_room_by_itself_fails_the_step_without_a_rerun(monkeypatch, tmp_path):
    calls = scripted(monkeypatch, [("short", None, 13400, 2000, "partial")])
    passed, output = fit.run(["t.py"], 60, tmp_path)
    assert (passed, len(calls), fit.learned_peak_mb) == (False, 1, 4000)
    assert output.endswith("the test selection outgrew its memory: one worker held 13400 MiB of 26800 MiB")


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
    assert [spread(cmd) for cmd in calls] == [6, 10, 10]
    assert fit.learned_peak_mb == 1000


def test_three_stops_at_one_worker_fail_by_name_with_no_verdict(monkeypatch, tmp_path):
    calls = scripted(monkeypatch, [("short", None, 3000, 100, "")] * 3)
    with pytest.raises(fit.Starved, match="stopped 3 times at one worker"):
        fit.run(["t.py"], 60, tmp_path, most=1)
    assert len(calls) == 3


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


def test_each_test_s_cpu_time_with_its_children_s_is_recorded_when_asked(monkeypatch, tmp_path):
    folder = tmp_path / "record"
    folder.mkdir()
    tests = (
        "import subprocess\nimport sys\n\n\ndef test_child():\n"
        "    subprocess.run([sys.executable, '-c', 'import time\\nend = time.process_time() + 0.5\\n"
        "while time.process_time() < end:\\n    pass'])\n\n\ndef test_idle():\n    pass\n"
    )
    passed, output, _ = stepped(monkeypatch, tmp_path, tests, 120, {**os.environ, fit.RECORD: str(folder)})
    assert passed is True, output
    used = {}
    for part in folder.glob("*.json"):
        used.update(json.loads(part.read_text()))
    assert used["test_x.py::test_child"] > 0.4 > used["test_x.py::test_idle"]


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

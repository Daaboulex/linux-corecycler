"""memory_tab _StressWorker: sizing from the one memory budget, run and stop."""

from __future__ import annotations

import io
import os
import signal
import subprocess
import sys as _sys
import threading
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

from corecycler.engine import detector as kernel
from corecycler.engine.memory_budget import MemoryBudget, MemoryBudgetUnavailable
from corecycler.engine.memory_faults import Reported

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)


def _budget(usable_mb: int, minimum_mb: int = 256) -> MemoryBudget:
    return MemoryBudget(
        total_mb=16384,
        available_mb=12288,
        cgroup_limit_mb=None,
        cgroup_used_mb=None,
        cgroup_limit_source=None,
        ceiling_mb=12288,
        headroom_mb=12288 - usable_mb,
        usable_mb=usable_mb,
        instances=1,
        per_instance_mb=usable_mb,
        launch_minimum_mb=5,
        minimum_per_instance_mb=minimum_mb,
    )


class _Watch:
    def __init__(
        self, reported: Reported | None = None, seen: list | None = None, earlier: Reported | None = None
    ) -> None:
        self._reported = Reported() if reported is None else reported
        self._earlier = Reported() if earlier is None else earlier
        self.seen = [] if seen is None else seen

    def start(self) -> None:
        self.seen.append("watch started")

    def so_far(self) -> Reported:
        self.seen.append("read before the run")
        return self._earlier

    def ended(self) -> Reported:
        self.seen.append("watch ended")
        return self._reported

    def close(self) -> None:
        self.seen.append("watch closed")


@pytest.fixture(autouse=True)
def quiet_kernel(monkeypatch):
    import corecycler.gui.memory_tab as mt

    monkeypatch.setattr(mt, "FaultWatch", _Watch)


@pytest.fixture(autouse=True)
def nothing_left_behind(request, monkeypatch):
    if "real_group" not in request.fixturenames:
        monkeypatch.setattr("os.killpg", MagicMock(side_effect=ProcessLookupError))


@pytest.fixture
def real_group():
    """The test's own processes are real, so their group is too."""


SOURCES = ("kernel log read", "EDAC counters not read: no memory controller listed")
WATCHED = "Error sources: kernel log read; EDAC counters not read: no memory controller listed"


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _proc(stdout="Status: PASS\n", stderr="", returncode=0, timeout_first=False):
    proc = MagicMock()
    proc.pid = 4242
    proc.returncode = returncode
    proc.poll.return_value = None
    if timeout_first:
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired("cmd", 1),
            (stdout, stderr),
        ]
    else:
        proc.communicate.return_value = (stdout, stderr)
    return proc


def _run_worker(monkeypatch, tool, proc=None, budget=None, popen_error=None, ran_s=60.0, stop=None):
    import corecycler.gui.memory_tab as mt

    _qapp()
    results: list = []
    worker = mt._StressWorker(tool, 1, io.BytesIO())
    if stop is not None:
        worker._stop = stop
    worker.done.connect(lambda verdict, out: results.append((verdict, out)))
    monkeypatch.setattr(mt, "memory_budget", lambda *_a, **_kw: budget or _budget(2048))
    now = [1000.0]
    monkeypatch.setattr(mt, "monotonic", lambda: now[0])
    if popen_error is not None:
        monkeypatch.setattr("subprocess.Popen", MagicMock(side_effect=popen_error))
    elif proc is not None:
        ran = proc.communicate

        def communicate(*args, **kwargs):
            now[0] += ran_s
            return ran(*args, **kwargs)

        proc.communicate = MagicMock(side_effect=communicate)
        monkeypatch.setattr("subprocess.Popen", MagicMock(return_value=proc))
    worker.run()
    return results


class TestStressWorkerRun:
    def test_unknown_tool_reports_failure(self, monkeypatch):
        results = _run_worker(monkeypatch, "bogus-tool")
        assert results == [("No verdict", "Unknown tool: bogus-tool")]

    def test_stressapptest_pass(self, monkeypatch):
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc())
        assert results[0][0] == "PASS"

    def test_stressapptest_failure_text(self, monkeypatch):
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc(stdout="Page Error: miscompare on CPU 3\n"))
        assert results[0] == ("FAIL", "Page Error: miscompare on CPU 3")

    @pytest.mark.req("EC.G9")
    def test_stressapptest_ending_cleanly_without_its_status_line_says_so(self, monkeypatch):
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc(stdout="", returncode=0))
        assert results[0][0] == "No verdict"
        assert "ended with exit 0" in results[0][1]

    @pytest.mark.req("EC.G9")
    @pytest.mark.parametrize("tool", ["stressapptest", "stress-ng --vm"])
    def test_a_clean_run_that_ends_before_the_time_asked_is_no_pass_naming_both_times(self, monkeypatch, tool):
        results = _run_worker(monkeypatch, tool, proc=_proc(), ran_s=59.9)
        assert results == [("No verdict", f"Status: PASS\n\n{tool} ended after 59 s of the 60 s asked")]

    @pytest.mark.req("EC.G9")
    @pytest.mark.parametrize("tool", ["stressapptest", "stress-ng --vm"])
    def test_a_clean_run_of_exactly_the_time_asked_passes(self, monkeypatch, tool):
        assert _run_worker(monkeypatch, tool, proc=_proc(), ran_s=60.0) == [("PASS", "Status: PASS\n")]

    @pytest.mark.req("EC.G9")
    def test_a_run_that_fails_early_keeps_its_failure(self, monkeypatch):
        failed = _proc(stdout="Page Error: miscompare on CPU 3\n")
        assert _run_worker(monkeypatch, "stressapptest", proc=failed, ran_s=3.0) == [
            ("FAIL", "Page Error: miscompare on CPU 3")
        ]

    @pytest.mark.req("EC.G9")
    def test_a_run_that_ends_early_with_a_failed_exit_keeps_naming_that_exit(self, monkeypatch):
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc(stdout="", returncode=-9), ran_s=3.0)
        assert results == [("No verdict", "\nstressapptest ended with killed by signal 9 and reported no result")]

    def test_the_tool_gets_its_whole_duration_before_any_kill(self, monkeypatch):
        proc = _proc()
        _run_worker(monkeypatch, "stressapptest", proc=proc)
        assert proc.communicate.call_args.kwargs["timeout"] >= 60

    def test_stressapptest_without_its_status_line_gives_no_verdict(self, monkeypatch):
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc(stdout="", returncode=-9))
        assert results[0][0] == "No verdict"
        assert "killed by signal 9" in results[0][1]

    def test_stressapptest_is_sized_by_the_one_budget(self, monkeypatch):
        popen = MagicMock(return_value=_proc())
        import corecycler.gui.memory_tab as mt

        _qapp()
        worker = mt._StressWorker("stressapptest", 2, io.BytesIO())
        asked = []

        def fake_budget(instances, minimum_per_instance_mb, **_kw):
            asked.append((instances, minimum_per_instance_mb))
            return _budget(9216)

        monkeypatch.setattr(mt, "memory_budget", fake_budget)
        monkeypatch.setattr("subprocess.Popen", popen)
        worker.run()
        cmd = popen.call_args[0][0]
        assert cmd[0] == "stressapptest"
        assert cmd[cmd.index("-M") + 1] == "9216"
        assert str(2 * 60) in cmd
        assert asked[0][0] == 1
        assert asked[0][1] >= 1

    @pytest.mark.req("T23.memory.budget")
    @pytest.mark.parametrize(("counted", "threads"), [(16, 16), (None, 1)])
    def test_stressapptest_states_its_minimum_for_the_cpus_the_system_counts_or_for_one(
        self, monkeypatch, counted, threads
    ):
        import corecycler.gui.memory_tab as mt

        asked: list = []
        minimums: list = []
        monkeypatch.setattr("os.cpu_count", lambda: counted)
        monkeypatch.setattr(
            mt.StressapptestBackend, "minimum_memory_mb", staticmethod(lambda copies: asked.append(copies) or 7)
        )
        monkeypatch.setattr(
            mt, "memory_budget", lambda _instances, minimum, **_kw: minimums.append(minimum) or _budget(2048)
        )
        assert mt.stress_command("stressapptest", 60)[0] == "stressapptest"
        assert (asked, minimums) == ([threads], [7])

    @pytest.mark.req("T23.memory.budget")
    def test_stress_ng_is_sized_by_the_one_budget_and_never_by_a_share_of_the_machine(self, monkeypatch):
        popen = MagicMock(return_value=_proc(stdout=""))
        import corecycler.gui.memory_tab as mt

        _qapp()
        worker = mt._StressWorker("stress-ng --vm", 2, io.BytesIO())
        asked = []

        def fake_budget(instances, launch_minimum_mb, **_kw):
            asked.append((instances, launch_minimum_mb))
            return _budget(9216)

        monkeypatch.setattr(mt, "memory_budget", fake_budget)
        monkeypatch.setattr("subprocess.Popen", popen)
        worker.run()
        assert popen.call_args[0][0] == [
            "stress-ng",
            "--vm",
            "1",
            "--vm-bytes",
            "9216m",
            "--verify",
            "--timeout",
            "120s",
        ]
        assert asked == [(1, 0)]

    @pytest.mark.req("T23.memory.budget")
    @pytest.mark.parametrize("tool", ["stressapptest", "stress-ng --vm"])
    def test_a_share_below_the_minimum_launches_nothing_and_names_the_tool_and_the_numbers(self, monkeypatch, tool):
        popen = MagicMock(return_value=_proc())
        monkeypatch.setattr("subprocess.Popen", popen)
        results = _run_worker(monkeypatch, tool, budget=_budget(255, minimum_mb=256))
        assert not popen.called
        assert results[0][0] == "No verdict"
        assert results[0][1].startswith(f"Not enough free memory for {tool}: ")
        assert "1 x 255 MB" in results[0][1]
        assert "floor 256 MB" in results[0][1]

    @pytest.mark.req("T23.memory.budget")
    @pytest.mark.parametrize(("tool", "sized"), [("stressapptest", "256"), ("stress-ng --vm", "256m")])
    def test_a_share_of_exactly_the_minimum_launches_with_it(self, monkeypatch, tool, sized):
        popen = MagicMock(return_value=_proc())
        monkeypatch.setattr("subprocess.Popen", popen)
        _run_worker(monkeypatch, tool, budget=_budget(256, minimum_mb=256))
        assert sized in popen.call_args[0][0]

    def test_an_unreadable_budget_is_reported_not_guessed(self, monkeypatch):
        import corecycler.gui.memory_tab as mt

        popen = MagicMock(return_value=_proc())
        monkeypatch.setattr("subprocess.Popen", popen)
        _qapp()
        results: list = []
        worker = mt._StressWorker("stressapptest", 1, io.BytesIO())
        worker.done.connect(lambda verdict, out: results.append((verdict, out)))

        def refuse(*_a, **_kw):
            raise MemoryBudgetUnavailable("/proc/meminfo lacks MemAvailable")

        monkeypatch.setattr(mt, "memory_budget", refuse)
        worker.run()
        assert not popen.called
        assert results == [("No verdict", "/proc/meminfo lacks MemAvailable")]

    def test_stress_ng_passes_only_on_a_clean_exit(self, monkeypatch):
        results = _run_worker(monkeypatch, "stress-ng --vm", proc=_proc(stdout="", returncode=0))
        assert results[0][0] == "PASS"
        results = _run_worker(monkeypatch, "stress-ng --vm", proc=_proc(stdout="", returncode=3))
        assert results[0][0] == "No verdict"
        assert "exit 3" in results[0][1]

    @pytest.mark.req("EC.G9")
    @pytest.mark.req("EC.G9")
    def test_a_finding_that_is_not_silicon_gives_no_verdict_naming_it(self, monkeypatch):
        said = "Status: FAIL - test encountered procedural errors\n"
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc(stdout=said, returncode=1))
        assert results[0] == ("No verdict", "Status: FAIL - test encountered procedural errors")

    def test_the_reason_survives_the_tabs_cut_of_a_long_output(self, monkeypatch):
        long = "x" * 2000
        results = _run_worker(monkeypatch, "stress-ng --vm", proc=_proc(stdout=long, returncode=-9))
        assert "killed by signal 9" in results[0][1][-500:]

    def test_an_out_of_memory_kill_is_no_pass(self, monkeypatch):
        results = _run_worker(monkeypatch, "stress-ng --vm", proc=_proc(stdout="", returncode=-9))
        assert results[0][0] == "No verdict"
        assert "killed by signal 9" in results[0][1]

    @pytest.mark.req("EC.G9")
    def test_a_stress_ng_verify_failure_fails(self, monkeypatch):
        failed = "stress-ng: fail:  [4211] vm: detected 3 bit errors while stressing memory\n"
        results = _run_worker(monkeypatch, "stress-ng --vm", proc=_proc(stdout=failed, returncode=2))
        assert results[0][0] == "FAIL"
        assert "detected 3 bit errors" in results[0][1]

    @pytest.mark.req("EC.G9")
    def test_timeout_kills_process_group_then_collects(self, monkeypatch):
        proc = _proc(timeout_first=True)
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        killed: list = []
        monkeypatch.setattr("os.killpg", lambda pgid, s: killed.append((pgid, s)))
        results = _run_worker(monkeypatch, "stressapptest", proc=proc)
        assert killed and killed[0][0] == 999
        assert results[0][0] == "No verdict"
        assert "did not stop" in results[0][1]

    @pytest.mark.req("T23.memory.kept")
    def test_a_run_killed_for_overrunning_keeps_what_the_tool_printed_and_ends_with_the_reason(self, monkeypatch):
        proc = _proc(stdout="Log: Commandline - stressapptest -W\nLog: 1 nodes, 16 cpus.\n", timeout_first=True)
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        monkeypatch.setattr("os.killpg", lambda *_a: None)
        results = _run_worker(monkeypatch, "stressapptest", proc=proc)
        assert results == [
            (
                "No verdict",
                "Log: Commandline - stressapptest -W\nLog: 1 nodes, 16 cpus.\n\n"
                "stressapptest did not stop within 120 s and was killed",
            )
        ]

    @pytest.mark.req("T23.memory.kept")
    def test_a_run_killed_for_overrunning_names_the_kill_whatever_time_the_clock_gives(self, monkeypatch):
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        monkeypatch.setattr("os.killpg", lambda *_a: None)
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc(timeout_first=True), ran_s=10.0)
        assert results == [("No verdict", "Status: PASS\n\nstressapptest did not stop within 120 s and was killed")]

    @pytest.mark.req("T23.memory.kept")
    @pytest.mark.parametrize(
        ("tool", "printed", "error"),
        [
            ("stressapptest", "Log: started\nPage Error: miscompare on CPU 3\n", "Page Error: miscompare on CPU 3"),
            (
                "stress-ng --vm",
                "stress-ng: fail:  [4211] vm: detected 3 bit errors while stressing memory\n",
                "stress-ng: fail:  [4211] vm: detected 3 bit errors while stressing memory",
            ),
        ],
    )
    def test_an_error_the_tool_reported_before_it_overran_fails_the_run_naming_both(
        self, monkeypatch, tool, printed, error
    ):
        proc = _proc(stdout=printed, returncode=-9, timeout_first=True)
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        monkeypatch.setattr("os.killpg", lambda *_a: None)
        results = _run_worker(monkeypatch, tool, proc=proc)
        assert results == [("FAIL", f"{error}\n{tool} did not stop within 120 s and was killed")]

    @pytest.mark.req("T23.memory.kept")
    @pytest.mark.parametrize(
        ("printed", "ended"),
        [
            (
                "Page Error: miscompare on CPU 3\n",
                ("FAIL", "Page Error: miscompare on CPU 3\nstressapptest was stopped by the user"),
            ),
            ("Log: started\n", ("Stopped", "")),
        ],
    )
    def test_a_stop_keeps_an_error_the_tool_had_already_reported(self, monkeypatch, printed, ended):
        import corecycler.gui.memory_tab as mt

        _qapp()
        proc = _proc(returncode=-9)
        worker = mt._StressWorker("stressapptest", 1, io.BytesIO())
        results: list = []
        worker.done.connect(lambda verdict, out: results.append((verdict, out)))
        monkeypatch.setattr(mt, "memory_budget", lambda *_a, **_kw: _budget(2048))
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        monkeypatch.setattr("os.killpg", lambda *_a: None)

        def stopped_while_running(timeout=None):
            worker.stop()
            return (printed, "")

        proc.communicate.side_effect = stopped_while_running
        monkeypatch.setattr("subprocess.Popen", MagicMock(return_value=proc))
        worker.run()
        assert results == [ended]

    @pytest.mark.req("T23.memory.faults")
    @pytest.mark.parametrize(
        ("verdict", "reported", "ends"),
        [
            ("PASS", Reported(), ("PASS", "said")),
            ("PASS", Reported(sources=SOURCES), ("PASS", f"said\n{WATCHED}")),
            ("PASS", Reported(("machine check: x",), (), SOURCES), ("FAIL", f"said\nmachine check: x\n{WATCHED}")),
            ("No verdict", Reported(("machine check: x",)), ("FAIL", "said\nmachine check: x")),
            ("Stopped", Reported(("EDAC mc0 counted 1 corrected",)), ("FAIL", "said\nEDAC mc0 counted 1 corrected")),
            ("FAIL", Reported(("machine check: x",)), ("FAIL", "said\nmachine check: x")),
            ("PASS", Reported((), ("kernel trouble: y",)), ("No verdict", "said\nkernel trouble: y")),
            ("FAIL", Reported((), ("kernel trouble: y",)), ("FAIL", "said\nkernel trouble: y")),
            ("Stopped", Reported((), ("program fault: z",), SOURCES), ("Stopped", "program fault: z")),
            ("Stopped", Reported(sources=SOURCES), ("Stopped", "")),
            (
                "PASS",
                Reported(("machine check: x",), ("kernel trouble: y",), SOURCES),
                ("FAIL", f"said\nmachine check: x\nkernel trouble: y\n{WATCHED}"),
            ),
        ],
    )
    def test_what_the_kernel_reported_during_the_run_decides_after_the_tool(self, verdict, reported, ends):
        from corecycler.gui.memory_tab import with_kernel_report

        assert with_kernel_report(verdict, "said", reported, Reported()) == ends

    @pytest.mark.req("T23.memory.earlier")
    @pytest.mark.parametrize(
        ("verdict", "ends"),
        [
            ("PASS", f"said\nkernel trouble: y\nbefore the run: machine check: x\n{WATCHED}"),
            ("FAIL", f"said\nkernel trouble: y\nbefore the run: machine check: x\n{WATCHED}"),
            ("Stopped", "kernel trouble: y\nbefore the run: machine check: x"),
        ],
    )
    def test_what_came_before_the_run_is_told_after_what_came_while_it_ran_and_judges_nothing(self, verdict, ends):
        from corecycler.gui.memory_tab import with_kernel_report

        during, earlier = (
            Reported((), ("kernel trouble: y",), SOURCES),
            Reported(("machine check: x",), (), ("not told",)),
        )
        judged = "No verdict" if verdict == "PASS" else verdict
        assert with_kernel_report(verdict, "said", during, earlier) == (judged, ends)
        alone = Reported(), Reported((), ("program fault: z",))
        assert with_kernel_report("PASS", "said", *alone) == ("PASS", "said\nbefore the run: program fault: z")

    @pytest.mark.req("T23.memory.faults")
    def test_a_clean_run_during_which_the_kernel_reported_a_machine_check_fails(self, monkeypatch):
        import corecycler.gui.memory_tab as mt

        seen: list = []
        reported = Reported(("machine check: CPU 3: corrected, bank 4",), (), SOURCES)
        monkeypatch.setattr(mt, "FaultWatch", lambda: _Watch(reported, seen))
        proc = _proc()
        ran = proc.communicate.return_value
        proc.communicate = MagicMock(side_effect=lambda *_a, **_kw: seen.append("tool ran") or ran)
        results = _run_worker(monkeypatch, "stressapptest", proc=proc)
        assert results == [("FAIL", f"Status: PASS\n\nmachine check: CPU 3: corrected, bank 4\n{WATCHED}")]
        assert seen == ["watch started", "read before the run", "tool ran", "watch ended", "watch closed"]

    @pytest.mark.req("T23.memory.late")
    @pytest.mark.parametrize(
        ("printed", "code", "waits"),
        [("Status: PASS\n", 0, [6.0]), ("", 3, [6.0]), ("Page Error: miscompare on CPU 3\n", 1, [])],
        ids=["a pass", "no verdict", "a failure"],
    )
    def test_the_kernel_is_read_one_poll_after_the_tool_ended_unless_the_tool_had_found_an_error(
        self, monkeypatch, printed, code, waits
    ):
        import corecycler.gui.memory_tab as mt

        seen: list = []

        class Stop(threading.Event):
            def wait(self, timeout=None):
                seen.append(timeout)
                return False

        monkeypatch.setattr(kernel, "mce_settle_s", lambda: 6.0)
        monkeypatch.setattr(mt, "FaultWatch", lambda: _Watch(seen=seen))
        proc = _proc(stdout=printed, returncode=code)
        ran = proc.communicate.return_value
        proc.communicate = MagicMock(side_effect=lambda *_a, **_kw: seen.append("tool ran") or ran)
        _run_worker(monkeypatch, "stressapptest", proc=proc, stop=Stop())
        assert seen == ["watch started", "read before the run", "tool ran", *waits, "watch ended", "watch closed"]

    @pytest.mark.req("T23.memory.late")
    @pytest.mark.parametrize(
        ("printed", "code", "reported", "ended"),
        [
            ("Status: PASS\n", 0, Reported(), ("Stopped", "")),
            (
                "Log: started\n",
                3,
                Reported(),
                ("No verdict", "Log: started\n\nstressapptest ended with exit 3 and reported no result"),
            ),
            ("Status: PASS\n", 0, Reported(("machine check: x",)), ("FAIL", "Status: PASS\n\nmachine check: x")),
        ],
        ids=["a pass", "no verdict", "an error of the kernel"],
    )
    def test_a_stop_in_that_wait_ends_it_at_once_and_takes_a_pass_away(
        self, monkeypatch, printed, code, reported, ended
    ):
        import corecycler.gui.memory_tab as mt

        stop = threading.Event()
        monkeypatch.setattr(kernel, "mce_settle_s", lambda: 60.0)
        monkeypatch.setattr(mt, "FaultWatch", lambda: _Watch(reported))
        late = threading.Timer(0.2, stop.set)
        late.start()
        proc = _proc(stdout=printed, returncode=code)
        [(verdict, said)] = _run_worker(monkeypatch, "stressapptest", proc=proc, stop=stop)
        assert not late.is_alive()
        assert (verdict, said) == ended

    @pytest.mark.req("RUN.poll")
    @pytest.mark.parametrize("stopped", [False, True])
    def test_what_the_raised_poll_logs_is_waited_for_and_read_before_the_run_and_a_stop_in_that_wait_starts_nothing(
        self, monkeypatch, stopped
    ):
        import corecycler.gui.memory_tab as mt

        seen: list = []
        stop = threading.Event()

        @contextmanager
        def poll(_say, wait):
            if stopped:
                stop.set()
            seen.append(("waited", wait(0.0)))
            yield ()

        monkeypatch.setattr(kernel, "hand_run_mce_poll", poll)
        monkeypatch.setattr(mt, "FaultWatch", lambda: _Watch(seen=seen))
        proc = _proc()
        results = _run_worker(monkeypatch, "stressapptest", proc=proc, stop=stop)
        if stopped:
            assert results == [("Stopped", "")]
            assert seen == ["watch started", ("waited", True), "read before the run", "watch closed"]
            assert not proc.communicate.called
        else:
            assert results == [("PASS", "Status: PASS\n")]
            assert seen == [
                "watch started",
                ("waited", False),
                "read before the run",
                "watch ended",
                "watch closed",
            ]

    @pytest.mark.req("T23.memory.earlier")
    @pytest.mark.parametrize(
        ("given", "ends"),
        [
            ({"proc": True}, ("PASS", "Status: PASS\n\nbefore the run: machine check: x")),
            ({"proc": True, "stop": True}, ("Stopped", "before the run: machine check: x")),
            (
                {"budget": _budget(3)},
                (
                    "No verdict",
                    "Not enough free memory for stressapptest: "
                    f"{_budget(3).describe()}\nbefore the run: machine check: x",
                ),
            ),
            ({"popen_error": OSError("no binary")}, ("No verdict", "no binary\nbefore the run: machine check: x")),
        ],
        ids=["it ran", "stopped in the wait", "nothing to launch", "a launch that failed"],
    )
    def test_an_error_from_before_the_run_is_told_however_the_run_ends(self, monkeypatch, given, ends):
        import corecycler.gui.memory_tab as mt

        monkeypatch.setattr(mt, "FaultWatch", lambda: _Watch(earlier=Reported(("machine check: x",))))
        stop = threading.Event()
        if given.pop("stop", False):
            stop.set()
        if given.pop("proc", False):
            given["proc"] = _proc()
        assert _run_worker(monkeypatch, "stressapptest", stop=stop, **given) == [ends]

    @pytest.mark.req("RUN.poll")
    def test_the_tool_is_sized_by_the_memory_free_once_the_wait_is_over(self, monkeypatch):
        import corecycler.gui.memory_tab as mt

        free = [2048]

        @contextmanager
        def poll(_say, _wait):
            free[0] = 1024
            yield ()

        monkeypatch.setattr(kernel, "hand_run_mce_poll", poll)
        sized = mt.stress_command
        monkeypatch.setattr(mt, "stress_command", lambda *given: [*sized(*given), str(free[0])])
        _run_worker(monkeypatch, "stressapptest", proc=_proc())
        assert subprocess.Popen.call_args.args[0][-1] == "1024"

    @pytest.mark.req("RUN.poll")
    def test_a_run_goes_inside_a_raised_poll_and_names_what_still_hides_a_corrected_error(self, monkeypatch):
        import corecycler.gui.memory_tab as mt

        seen: list = []

        @contextmanager
        def poll(_say, _wait):
            seen.append("raised")
            yield ("the poll stays slow",)
            seen.append("back")

        monkeypatch.setattr(kernel, "hand_run_mce_poll", poll)
        monkeypatch.setattr(mt, "FaultWatch", lambda: _Watch(Reported(sources=SOURCES), seen))
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc())
        assert results == [("PASS", f"Status: PASS\n\n{WATCHED}; the poll stays slow")]
        assert seen == ["watch started", "raised", "read before the run", "watch ended", "back", "watch closed"]

    @pytest.mark.req("T23.memory.kept")
    @pytest.mark.parametrize(("code", "ran_s"), [(0, 60.0), (3, 60.0), (0, 20.0)])
    def test_a_long_output_is_shown_by_its_end_and_every_reason_whole(self, monkeypatch, code, ran_s):
        import corecycler.gui.memory_tab as mt

        record = "machine check: " + "y" * 900
        monkeypatch.setattr(mt, "FaultWatch", lambda: _Watch(Reported((record,), (), SOURCES)))
        long = f"begins{'x' * 2000}ends"
        proc = _proc(stdout=long, returncode=code)
        [(verdict, said)] = _run_worker(monkeypatch, "stress-ng --vm", proc=proc, ran_s=ran_s)
        assert verdict == "FAIL"
        assert "begins" not in said and "ends\n" in said
        assert said.endswith(f"\n{record}\n{WATCHED}")

    @pytest.mark.req("T23.memory.faults")
    def test_a_run_that_never_starts_its_tool_is_not_judged_by_the_kernel_and_still_closes_its_log(self, monkeypatch):
        import corecycler.gui.memory_tab as mt

        seen: list = []
        monkeypatch.setattr(mt, "FaultWatch", lambda: _Watch(seen=seen))
        _run_worker(monkeypatch, "stressapptest", budget=_budget(3))
        _run_worker(monkeypatch, "stressapptest", popen_error=OSError("no binary"))
        assert seen == ["watch started", "read before the run", "watch closed"] * 2

    @pytest.mark.req("T23.memory.launch")
    def test_the_tool_is_started_only_by_the_engines_start_function(self, monkeypatch):
        import corecycler.gui.memory_tab as mt
        from corecycler.engine import execution

        _qapp()
        started: list = []
        proc = _proc()
        monkeypatch.setattr(execution, "launch", lambda cmd, **streams: started.append((cmd[0], streams)) or proc)
        monkeypatch.setattr("subprocess.Popen", MagicMock(side_effect=AssertionError("started beside the engine")))
        monkeypatch.setattr(mt, "memory_budget", lambda *_a, **_kw: _budget(2048))
        mt._StressWorker("stressapptest", 1, io.BytesIO()).run()
        assert started == [("stressapptest", {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True})]

    @pytest.mark.req("T23.memory.left")
    @pytest.mark.parametrize("leaves", [True, False], ids=["leaves a process", "leaves none"])
    def test_a_process_the_tool_leaves_running_is_killed_and_takes_the_pass_away(
        self, monkeypatch, tmp_path, real_group, leaves
    ):
        import corecycler.gui.memory_tab as mt

        _qapp()
        told = tmp_path / "told"
        os.mkfifo(told)
        reader = os.open(told, os.O_RDONLY | os.O_NONBLOCK)
        os.set_blocking(reader, True)
        child = "import time; time.sleep(20); print('still running', flush=True)"
        tool = (
            "import subprocess, sys\n"
            f"with open({str(told)!r}, 'w') as told:\n"
            f"    if {leaves}:\n"
            f"        subprocess.Popen([sys.executable, '-c', {child!r}], stdout=told, stderr=told)\n"
            "print('Status: PASS')\n"
        )
        monkeypatch.setattr(mt, "stress_command", lambda _tool, _seconds: [_sys.executable, "-c", tool])
        results: list = []
        worker = mt._StressWorker("stressapptest", 0, io.BytesIO())
        worker.done.connect(lambda verdict, out: results.append((verdict, out)))
        worker.run()
        heard = os.read(reader, 100)
        os.close(reader)
        named = "stressapptest ended and left processes running, which were killed"
        ended = ("No verdict", f"Status: PASS\n\n{named}") if leaves else ("PASS", "Status: PASS\n")
        assert (results, heard) == ([ended], b"")

    @pytest.mark.req("T23.memory.left")
    def test_a_failure_stays_a_failure_when_the_tool_left_a_process_running(self, monkeypatch):
        groups: list = []
        monkeypatch.setattr("os.killpg", lambda group, sent: groups.append((group, sent)))
        printed = "Page Error: miscompare on CPU 3\n"
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc(stdout=printed, returncode=1))
        assert results == [("FAIL", "Page Error: miscompare on CPU 3")]
        assert groups == [(4242, signal.SIGKILL)]

    @pytest.mark.req("T23.memory.left")
    def test_a_tool_that_ended_early_is_told_as_that_though_it_left_a_process_too(self, monkeypatch):
        monkeypatch.setattr("os.killpg", lambda *_a: None)
        results = _run_worker(monkeypatch, "stressapptest", proc=_proc(), ran_s=3.0)
        assert results == [("No verdict", "Status: PASS\n\nstressapptest ended after 3 s of the 60 s asked")]

    def test_launch_failure_is_reported(self, monkeypatch):
        results = _run_worker(monkeypatch, "stressapptest", popen_error=OSError("no binary"))
        assert results[0][0] == "No verdict"
        assert "no binary" in results[0][1]


class TestStressWorkerStop:
    @pytest.mark.req("EC.G9")
    def test_a_stop_by_the_user_says_stopped(self, monkeypatch):
        import corecycler.gui.memory_tab as mt

        _qapp()
        proc = _proc(stdout="", returncode=-9)
        worker = mt._StressWorker("stress-ng --vm", 1, io.BytesIO())
        results: list = []
        worker.done.connect(lambda verdict, _out: results.append(verdict))
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        monkeypatch.setattr("os.killpg", lambda *_a: None)

        def stopped_while_running(timeout=None):
            worker.stop()
            return ("", "")

        proc.communicate.side_effect = stopped_while_running
        monkeypatch.setattr("subprocess.Popen", MagicMock(return_value=proc))
        worker.run()
        assert results == ["Stopped"]

    @pytest.mark.req("EC.G9")
    def test_a_stop_while_the_tool_is_being_started_kills_it_before_it_is_waited_for(self, monkeypatch):
        import corecycler.gui.memory_tab as mt
        from corecycler.engine import execution

        _qapp()
        done, proc = [], _proc(stdout="", returncode=-9)
        worker = mt._StressWorker("stressapptest", 1, io.BytesIO())
        monkeypatch.setattr(mt, "memory_budget", lambda *_a, **_kw: _budget(2048))
        monkeypatch.setattr(execution, "launch", lambda *_a, **_kw: worker.stop() or proc)
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        monkeypatch.setattr("os.killpg", lambda group, sent: done.append((group, sent)))
        proc.communicate.side_effect = lambda **_kw: done.append("waited for") or ("", "")
        worker.done.connect(lambda verdict, _out: done.append(verdict))
        worker.run()
        assert done == [(999, signal.SIGKILL), "waited for", (4242, signal.SIGKILL), "Stopped"]

    @pytest.mark.req("EC.G9")
    def test_a_stop_as_the_run_overran_says_stopped(self, monkeypatch):
        import corecycler.gui.memory_tab as mt

        _qapp()
        proc = _proc(returncode=-9)
        worker = mt._StressWorker("stressapptest", 1, io.BytesIO())
        results: list = []
        worker.done.connect(lambda verdict, out: results.append((verdict, out)))
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        monkeypatch.setattr("os.killpg", lambda *_a: None)
        monkeypatch.setattr(mt, "memory_budget", lambda *_a, **_kw: _budget(2048))
        waits: list = []

        def stopped_as_it_overran(timeout=None):
            waits.append(timeout)
            if len(waits) == 1:
                worker.stop()
                raise subprocess.TimeoutExpired("cmd", timeout)
            return ("Log: started\n", "")

        proc.communicate.side_effect = stopped_as_it_overran
        monkeypatch.setattr("subprocess.Popen", MagicMock(return_value=proc))
        worker.run()
        assert results == [("Stopped", "")]

    @pytest.mark.req("EC.G9")
    def test_a_run_stopped_before_it_began_still_says_why_nothing_could_be_launched(self, monkeypatch):
        import corecycler.gui.memory_tab as mt

        _qapp()
        worker = mt._StressWorker("bogus-tool", 1, io.BytesIO())
        results: list = []
        worker.done.connect(lambda verdict, out: results.append((verdict, out)))
        monkeypatch.setattr("subprocess.Popen", MagicMock(side_effect=AssertionError("a tool was started")))
        worker.stop()
        worker.run()
        assert results == [("No verdict", "Unknown tool: bogus-tool")]

    def _worker(self, proc):
        import corecycler.gui.memory_tab as mt

        _qapp()
        worker = mt._StressWorker("stressapptest", 1, io.BytesIO())
        worker._process = proc
        return worker

    def test_stop_without_process_is_a_noop(self):
        self._worker(None).stop()

    def test_stop_after_exit_is_a_noop(self):
        proc = _proc()
        proc.poll.return_value = 0
        signals: list = []
        import os

        old = os.killpg
        os.killpg = lambda pgid, s: signals.append(s)
        try:
            self._worker(proc).stop()
        finally:
            os.killpg = old
        assert signals == []

    def test_stop_signals_the_group_with_sigkill(self, monkeypatch):
        proc = _proc()
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        signals: list = []
        monkeypatch.setattr("os.killpg", lambda pgid, s: signals.append((pgid, s)))
        self._worker(proc).stop()
        assert signals == [(999, signal.SIGKILL)]

    def test_stop_never_waits_on_the_process(self, monkeypatch):
        proc = _proc()
        monkeypatch.setattr("os.getpgid", lambda _pid: 999)
        monkeypatch.setattr("os.killpg", lambda pgid, s: None)
        self._worker(proc).stop()
        proc.wait.assert_not_called()
        proc.communicate.assert_not_called()

    def test_stop_tolerates_a_vanished_group(self, monkeypatch):
        proc = _proc()
        monkeypatch.setattr("os.getpgid", MagicMock(side_effect=ProcessLookupError))
        self._worker(proc).stop()
        proc.wait.assert_not_called()


@pytest.mark.req("EC.real")
@pytest.mark.parametrize(
    ("tool", "captured"),
    [("stress-ng --vm", "stress-ng-0.22.01-vm-clean.txt"), ("stressapptest", "stressapptest-1.0.11-clean.txt")],
)
def test_the_memory_test_passes_a_real_clean_run(tool, captured):
    from pathlib import Path

    from corecycler.gui.memory_tab import memory_verdict

    output = (Path(__file__).parent / "fixtures" / "backends" / captured).read_text()
    assert memory_verdict(tool, output, 0) == ("PASS", output[-500:])


@pytest.mark.req("EC.G9")
@pytest.mark.parametrize(("returncode", "ended"), [(1, "exit 1"), (-9, "killed by signal 9")])
def test_a_stressapptest_pass_line_followed_by_a_failed_exit_is_no_verdict_naming_both(returncode, ended):
    from pathlib import Path

    from corecycler.gui.memory_tab import memory_verdict

    output = (Path(__file__).parent / "fixtures" / "backends" / "stressapptest-1.0.11-clean.txt").read_text()
    assert "Status: PASS" in output
    assert memory_verdict("stressapptest", output, returncode) == (
        "No verdict",
        f"{output[-500:]}\nstressapptest reported PASS and then ended with {ended}",
    )


@pytest.mark.req("EC.G9")
def test_a_stressapptest_pass_line_beside_a_hardware_error_fails_naming_the_error():
    from pathlib import Path

    from corecycler.gui.memory_tab import memory_verdict

    clean = (Path(__file__).parent / "fixtures" / "backends" / "stressapptest-1.0.11-clean.txt").read_text()
    error = "Page Error: miscompare on CPU 3"
    for output in (f"{error}\n{clean}", f"{clean}\n{error}\n"):
        assert memory_verdict("stressapptest", output, 0) == ("FAIL", error)


@pytest.mark.req("EC.G9")
def test_a_clean_stressapptest_exit_without_its_pass_line_is_no_verdict_naming_the_missing_result():
    from corecycler.gui.memory_tab import memory_verdict

    assert memory_verdict("stressapptest", "Stats: Completed", 0) == (
        "No verdict",
        "Stats: Completed\nstressapptest ended with exit 0 and reported no result",
    )

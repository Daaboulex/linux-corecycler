"""Orchestration spec for CoreScheduler over the execution engine."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from corecycler.engine import detector as kernel
from corecycler.engine import execution
from corecycler.engine import scheduler as scheduler_mod
from corecycler.engine.backends.base import LaneSignal, Outcome, StressConfig, StressResult
from corecycler.engine.scheduler import (
    CoreScheduler,
    CoreTestStatus,
    SchedulerConfig,
    TestState,
)
from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.monitor.hwmon import SensorRead


class RecordingBackend:
    name = "fake"

    def prepare(self, work_dir, config) -> None:
        pass

    def assert_prepared(self, work_dir) -> None:
        pass


class ScriptedSupervisor:
    script: ClassVar[list] = []
    created: ClassVar[list] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        ScriptedSupervisor.created.append(self)

    def run(self, lanes, config, duration):
        step = ScriptedSupervisor.script.pop(0)
        return step(self, lanes, config, duration)


def machine_check(cpu: int, said: str = "corrected error, bank 1") -> kernel.CoreMachineCheck:
    return kernel.CoreMachineCheck(cpu=cpu, bank=1, corrected=True, message=said, raw_ts=0.0)


def sensors_at(temperature: float):
    return lambda: SimpleNamespace(read=lambda: SensorRead(hottest=temperature))


@pytest.fixture(autouse=True)
def scripted(monkeypatch):
    ScriptedSupervisor.script = []
    ScriptedSupervisor.created = []
    monkeypatch.setattr(scheduler_mod, "Supervisor", ScriptedSupervisor)
    return ScriptedSupervisor


def make_topo(cores: dict[int, tuple[int, ...]] | None = None) -> CPUTopology:
    topo = CPUTopology()
    for core_id, cpus in (cores or {0: (0, 16), 1: (1, 17)}).items():
        topo.cores[core_id] = PhysicalCore(core_id=core_id, ccd=core_id // 8, ccx=None, logical_cpus=cpus)
    return topo


def make_scheduler(tmp_path, *, topo=None, backend=None, **config) -> CoreScheduler:
    return CoreScheduler(
        topology=topo or make_topo(),
        backend=backend or RecordingBackend(),
        stress_config=StressConfig(),
        scheduler_config=SchedulerConfig(seconds_per_core=1, poll_interval=0.01, **config),
        work_dir=tmp_path / "work",
    )


def ok(core_id: int) -> StressResult:
    return StressResult(core_id=core_id, outcome=Outcome.PASS, detail="", duration_seconds=0.1)


def bad(core_id: int, msg: str = "mprime error: FATAL ERROR", outcome: Outcome = Outcome.COMPUTATION) -> StressResult:
    return StressResult(core_id=core_id, outcome=outcome, detail=msg, duration_seconds=0.1)


def cut(core_id: int) -> StressResult:
    return StressResult(core_id=core_id, outcome=Outcome.CUT_SHORT, detail="stopped", duration_seconds=0.1)


def step_pass(sup, lanes, config, duration):
    return {one.core_id: ok(one.core_id) for one in lanes}


def step_fail(sup, lanes, config, duration):
    return {one.core_id: bad(one.core_id) for one in lanes}


def pass_then_stop(sup, lanes, config, duration):
    sup.kwargs["stop_event"].set()
    return {one.core_id: ok(one.core_id) for one in lanes}


def stop_then_cut(sup, lanes, config, duration):
    sup.kwargs["stop_event"].set()
    return {one.core_id: cut(one.core_id) for one in lanes}


def returns(outcome: Outcome, detail: str):
    def step(sup, lanes, config, duration):
        return {one.core_id: bad(one.core_id, detail, outcome) for one in lanes}

    return step


def while_the_kernel_logs(*events, then=step_pass):
    def step(sup, lanes, config, duration):
        sup.kwargs["observed"].extend(events)
        return then(sup, lanes, config, duration)

    return step


def told_by(sched) -> list[tuple]:
    """Every result and finding of a run in the order it is told, as (what, core, outcome, detail)."""
    told: list[tuple] = []
    sched.on_core_finish.append(lambda core, result: told.append(("result", core, result.outcome, result.detail)))
    sched.on_core_found.append(lambda core, found: told.append(("found", core, found.outcome, found.detail)))
    return told


class TestDataShapes:
    def test_states(self):
        assert {s.name for s in TestState} == {"IDLE", "RUNNING", "STOPPING", "FINISHED"}

    def test_status_defaults(self):
        status = CoreTestStatus(core_id=3)
        assert status.state == "pending"
        assert status.iterations == 0
        assert status.errors == 0
        assert status.last_error is None

    def test_config_defaults(self):
        config = SchedulerConfig()
        assert config.seconds_per_core == 360
        assert config.cores_to_test is None
        assert config.stop_on_error is False
        assert config.cycle_count == 1
        assert config.require_thermal_sensor is False


class TestInit:
    def test_initial_state_and_statuses(self, tmp_path):
        sched = make_scheduler(tmp_path)
        assert sched.state == TestState.IDLE
        assert sorted(sched.core_status) == [0, 1]
        assert sched.core_status[0].ccd == 0
        assert sched.results == {0: [], 1: []}

    def test_specific_cores_only(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[1])
        assert sorted(sched.core_status) == [1]

    def test_default_work_dir_is_per_user(self):
        from corecycler.config.paths import resolve_work_dir

        sched = CoreScheduler(
            topology=make_topo(),
            backend=RecordingBackend(),
            stress_config=StressConfig(),
            scheduler_config=SchedulerConfig(),
        )
        assert sched.work_dir == resolve_work_dir()
        assert "/tmp/corecycler" not in str(sched.work_dir)

    def test_callbacks_start_empty(self, tmp_path):
        sched = make_scheduler(tmp_path)
        assert sched.on_core_start == []
        assert sched.on_test_complete == []


class TestRunOrchestration:
    def test_a_clean_run_records_a_pass_per_core(self, tmp_path):
        sched = make_scheduler(tmp_path)
        ScriptedSupervisor.script = [step_pass, step_pass]
        results = sched.run()
        assert sched.state == TestState.FINISHED
        assert [r[0].outcome for r in results.values()] == [Outcome.PASS, Outcome.PASS]
        assert all(s.state == "passed" for s in sched.core_status.values())
        assert all(s.iterations == 1 for s in sched.core_status.values())

    def test_one_thread_means_one_logical_cpu(self, tmp_path):
        sched = make_scheduler(tmp_path)
        seen: list[tuple[int, ...]] = []

        def capture(sup, lanes, config, duration):
            seen.extend(one.cpus for one in lanes)
            return {one.core_id: ok(one.core_id) for one in lanes}

        ScriptedSupervisor.script = [capture, capture]
        sched.run()
        assert seen == [(0,), (1,)]

    def test_two_threads_mean_both_smt_siblings(self, tmp_path):
        sched = make_scheduler(tmp_path)
        sched.stress_config.threads = 2
        sched._requested_threads = 2
        seen: list[tuple[int, ...]] = []

        def capture(sup, lanes, config, duration):
            seen.extend(one.cpus for one in lanes)
            return {one.core_id: ok(one.core_id) for one in lanes}

        ScriptedSupervisor.script = [capture, capture]
        sched.run()
        assert seen == [(0, 16), (1, 17)]

    @pytest.mark.req("VERDICT.4")
    @pytest.mark.parametrize(("threads", "shares"), [(1, [(16,), ()]), (2, [(), ()])])
    def test_a_lane_names_the_cpus_that_share_its_core_and_get_no_load(self, tmp_path, threads, shares):
        sched = make_scheduler(tmp_path, topo=make_topo({0: (0, 16), 1: (1,)}))
        sched._requested_threads = threads
        assert [sched._lane_for(core).shares_core for core in (0, 1)] == shares

    @pytest.mark.req("VERDICT.4")
    def test_every_idle_watch_covers_every_cpu_of_the_core(self, tmp_path, monkeypatch):
        watched: dict[str, set] = {}

        def watch(**kwargs):
            watched.setdefault(kwargs["phase"], set()).add(kwargs["cpus"])
            kwargs["stop_event"].wait(kwargs["duration"])

        monkeypatch.setattr(execution, "watch_idle", watch)
        asks = {"variable_load": True, "variable_load_interval": 0.1}
        asks |= {"idle_stability_test": 0.01, "idle_between_cores": 0.01}
        sched = make_scheduler(tmp_path, cores_to_test=[0], **asks)
        ScriptedSupervisor.script = [step_pass] * 9
        sched.run()
        phases = ("idle transition", "idle stability", "late machine checks", "inter-core idle")
        assert watched == dict.fromkeys(phases, {(0, 16)})

    def test_the_requested_width_survives_a_narrow_core(self, tmp_path):
        topo = make_topo({0: (0,), 1: (1, 17)})
        sched = make_scheduler(tmp_path, topo=topo)
        sched.stress_config.threads = 2
        sched._requested_threads = 2
        seen: list[tuple[tuple[int, ...], int]] = []

        def capture(sup, lanes, config, duration):
            seen.extend((one.cpus, config.threads) for one in lanes)
            return {one.core_id: ok(one.core_id) for one in lanes}

        ScriptedSupervisor.script = [capture, capture]
        sched.run()
        assert seen == [((0,), 2), ((1, 17), 2)]

    def test_a_failed_core_is_recorded_and_the_run_continues(self, tmp_path):
        sched = make_scheduler(tmp_path)
        ScriptedSupervisor.script = [step_fail, step_pass]
        results = sched.run()
        assert results[0][0].outcome is Outcome.COMPUTATION
        assert results[1][0].outcome is Outcome.PASS
        assert sched.core_status[0].state == "failed"
        assert sched.core_status[0].errors == 1
        assert sched.core_status[0].last_error == "mprime error: FATAL ERROR"

    def test_a_failed_cores_output_reaches_the_result(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        kept = StressResult(
            core_id=0, outcome=Outcome.COMPUTATION, detail="fail", duration_seconds=0.1, output="the tool's last lines"
        )
        ScriptedSupervisor.script = [lambda sup, lanes, c, d: {0: kept}]
        assert sched.run()[0][0].output == "the tool's last lines"

    def test_stop_on_error_ends_the_run_at_the_failure(self, tmp_path):
        sched = make_scheduler(tmp_path, stop_on_error=True)
        ScriptedSupervisor.script = [step_fail]
        results = sched.run()
        assert results[0][0].passed is False
        assert results[1] == []
        assert sched.core_status[1].state == "pending"

    def test_the_supervisors_outcome_reaches_the_result_unchanged(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        ScriptedSupervisor.script = [returns(Outcome.NOT_STARTED, "stress exited with code 2 at startup")]
        results = sched.run()
        assert results[0][0].outcome is Outcome.NOT_STARTED
        assert results[0][0].detail == "stress exited with code 2 at startup"

    def test_the_result_carries_the_slot_time_and_iteration(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0], cycle_count=2)

        def slow_pass(sup, lanes, config, duration):
            time.sleep(0.05)
            return {one.core_id: ok(one.core_id) for one in lanes}

        ScriptedSupervisor.script = [slow_pass, slow_pass]
        results = sched.run()
        assert [r.iterations_completed for r in results[0]] == [1, 2]
        assert all(r.duration_seconds >= 0.05 for r in results[0])

    def test_an_environment_outcome_ends_the_run_without_stop_on_error(self, tmp_path):
        sched = make_scheduler(tmp_path)
        ScriptedSupervisor.script = [returns(Outcome.THERMAL, "CPU temperature exceeded 95.0 C")]
        results = sched.run()
        assert results[0][0].outcome is Outcome.THERMAL
        assert results[1] == []
        assert sched._stop_requested

    def test_a_silicon_outcome_without_stop_on_error_keeps_going(self, tmp_path):
        sched = make_scheduler(tmp_path)
        ScriptedSupervisor.script = [returns(Outcome.OWN_CORE_MCE, "MCE during stress: x"), step_pass]
        results = sched.run()
        assert [r[0].outcome for r in results.values()] == [Outcome.OWN_CORE_MCE, Outcome.PASS]
        assert not sched._stop_requested

    def test_an_interrupted_core_gets_no_invented_result(self, tmp_path):
        sched = make_scheduler(tmp_path)
        ScriptedSupervisor.script = [stop_then_cut]
        results = sched.run()
        assert results[0] == []
        assert results[1] == []
        assert sched.core_status[0].state == "pending"
        assert sched.core_status[0].iterations == 0

    def test_multiple_cycles_visit_every_core_again(self, tmp_path):
        sched = make_scheduler(tmp_path, cycle_count=2)
        ScriptedSupervisor.script = [step_pass] * 4
        cycles: list[int] = []
        sched.on_cycle_complete.append(cycles.append)
        results = sched.run()
        assert cycles == [0, 1]
        assert [len(r) for r in results.values()] == [2, 2]
        assert all(s.iterations == 2 for s in sched.core_status.values())

    @pytest.mark.req("RUN.rounds")
    @pytest.mark.parametrize(
        ("steps", "completed"),
        [
            ([step_fail], []),
            ([step_pass, step_fail], [0]),
            ([step_pass, step_pass, step_fail], [0]),
            ([step_pass, stop_then_cut], []),
        ],
        ids=["ended by its first core", "ended by its last core", "ended in round 2", "stopped in its last core"],
    )
    def test_a_round_is_completed_only_when_every_core_of_it_has_its_result(self, tmp_path, steps, completed):
        sched = make_scheduler(tmp_path, cycle_count=2, stop_on_error=True)
        ScriptedSupervisor.script = list(steps)
        rounds: list[int] = []
        sched.on_cycle_complete.append(rounds.append)
        sched.run()
        assert rounds == completed

    @pytest.mark.req("RUN.verdict")
    @pytest.mark.parametrize(
        ("rounds", "state"),
        [
            ((Outcome.PASS, Outcome.PASS), "passed"),
            ((Outcome.COMPUTATION, Outcome.PASS), "failed"),
            ((Outcome.COMPUTATION, Outcome.NO_WORK_DONE), "failed"),
            ((Outcome.NO_WORK_DONE, Outcome.COMPUTATION), "failed"),
            ((Outcome.NO_WORK_DONE, Outcome.PASS), "unjudged"),
            ((Outcome.PASS, Outcome.HUNG), "unjudged"),
            ((Outcome.PASS, Outcome.THERMAL), "unjudged"),
        ],
        ids=lambda value: value if isinstance(value, str) else "+".join(value),
    )
    def test_a_core_s_rounds_give_one_state(self, tmp_path, rounds, state):
        sched = make_scheduler(tmp_path, cores_to_test=[0], cycle_count=2)
        ScriptedSupervisor.script = [
            step_pass if outcome is Outcome.PASS else returns(outcome, "why") for outcome in rounds
        ]
        ended = []
        sched.on_test_complete.append(ended.append)
        sched.run()
        assert sched.core_status[0].state == state
        assert ended == [{0: state}]

    @pytest.mark.req("RUN.rounds")
    def test_the_end_of_a_run_names_the_cores_it_never_tested(self, tmp_path):
        sched = make_scheduler(tmp_path, stop_on_error=True)
        ScriptedSupervisor.script = [step_fail]
        ended = []
        sched.on_test_complete.append(ended.append)
        sched.run()
        assert ended == [{0: "failed", 1: "pending"}]

    @pytest.mark.req("RUN.live")
    def test_a_core_whose_test_broke_off_in_an_error_ends_with_what_its_finished_rounds_said(self, tmp_path):
        def breaks(sup, lanes, config, duration):
            raise RuntimeError("the supervisor broke")

        sched = make_scheduler(tmp_path, cores_to_test=[0], cycle_count=2)
        ScriptedSupervisor.script = [step_fail, breaks]
        ended = []
        sched.on_test_complete.append(ended.append)
        with pytest.raises(RuntimeError, match="the supervisor broke"):
            sched.run()
        assert ended == [{0: "failed"}]

    @pytest.mark.req("RUN.live")
    def test_a_core_whose_test_broke_off_in_an_error_is_no_longer_told_as_under_test(self, tmp_path):
        def breaks(sup, lanes, config, duration):
            raise RuntimeError("the supervisor broke")

        sched = make_scheduler(tmp_path, cores_to_test=[0], cycle_count=2)
        told: list[tuple] = []
        sched.on_status_update.append(lambda core, status: told.append((core, status.state, status.current_phase)))
        sched.on_test_complete.append(lambda states: told.append(("end", states)))
        ScriptedSupervisor.script = [step_fail, breaks]
        with pytest.raises(RuntimeError, match="the supervisor broke"):
            sched.run()
        assert told[-3:] == [(0, "testing", "stress"), (0, "failed", ""), ("end", {0: "failed"})]

    @pytest.mark.req("RUN.live")
    def test_every_change_of_a_core_is_told_while_the_run_goes(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0], cycle_count=2, idle_between_cores=0.01)
        told: list[tuple] = []
        sched.on_status_update.append(
            lambda core, status: told.append((status.state, status.current_phase, status.errors))
        )
        ScriptedSupervisor.script = [step_pass, returns(Outcome.NOT_STARTED, "launch refused")]
        sched.run()
        assert told == [
            ("testing", "stress", 0),
            ("testing", "late machine checks", 0),
            ("testing", "inter-core idle", 0),
            ("passed", "", 0),
            ("testing", "stress", 0),
            ("testing", "late machine checks", 0),
            ("unjudged", "", 0),
            ("unjudged", "inter-core idle", 0),
            ("unjudged", "", 0),
        ]
        assert sched.core_status[0].last_error == "launch refused"

    @pytest.mark.req("RUN.live")
    @pytest.mark.parametrize(("first", "back_to"), [(step_pass, "passed"), (step_fail, "failed")])
    def test_a_core_cut_in_a_later_round_goes_back_to_what_its_finished_rounds_said(self, tmp_path, first, back_to):
        sched = make_scheduler(tmp_path, cores_to_test=[0], cycle_count=2)
        ScriptedSupervisor.script = [first, stop_then_cut]
        told: list[tuple[str, str]] = []
        sched.on_status_update.append(lambda core, status: told.append((status.state, status.current_phase)))
        sched.run()
        assert told[-2:] == [("testing", "stress"), (back_to, "")]

    @pytest.mark.req("RUN.live")
    def test_a_later_round_starts_from_no_time(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0], cycle_count=2)
        sched.core_status[0].elapsed_seconds = 600.0
        shown: list[float] = []
        sched.on_status_update.append(lambda core, status: shown.append(status.elapsed_seconds))
        ScriptedSupervisor.script = [step_pass, step_pass]
        sched.run()
        assert shown[0] == 0.0

    @pytest.mark.req("RUN.live")
    def test_the_time_shown_counts_from_the_core_s_start_through_every_launch(self, tmp_path, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(scheduler_mod, "time", SimpleNamespace(monotonic=lambda: now[0]))
        shown: list[float] = []

        def run_for(sup, lanes, config, duration):
            now[0] += duration
            sup.kwargs["hooks"].on_status(0, duration)
            shown.append(round(sched.core_status[0].elapsed_seconds, 2))
            return {one.core_id: ok(one.core_id) for one in lanes}

        def rest(**kwargs):
            now[0] += kwargs["duration"]

        monkeypatch.setattr(execution, "watch_idle", rest)
        sched = make_scheduler(tmp_path, cores_to_test=[0], variable_load=True, variable_load_interval=0.1)
        ScriptedSupervisor.script = [run_for] * 3
        sched.run()
        assert shown == [1.0, 1.1, 1.3]

    def test_callbacks_fire_in_order(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        ScriptedSupervisor.script = [step_pass]
        events: list[str] = []
        sched.on_core_start.append(lambda cid, cyc: events.append(f"start:{cid}:{cyc}"))
        sched.on_core_finish.append(lambda cid, res: events.append(f"finish:{cid}:{res.passed}"))
        sched.on_test_complete.append(lambda res: events.append("complete"))
        sched.run()
        assert events == ["start:0:0", "finish:0:True", "complete"]

    def test_a_core_missing_from_the_topology_is_skipped(self, tmp_path):
        sched = make_scheduler(tmp_path, topo=make_topo({0: (0, 16)}), cores_to_test=[0, 5])
        ScriptedSupervisor.script = [step_pass]
        results = sched.run()
        assert sched.core_status[5].state == "skipped"
        assert results[5] == []
        assert results[0][0].passed is True

    def test_stop_sets_the_stopping_state(self, tmp_path):
        sched = make_scheduler(tmp_path)
        sched.stop()
        assert sched.state == TestState.STOPPING

    def test_force_stop_is_stop(self, tmp_path):
        sched = make_scheduler(tmp_path)
        sched.force_stop()
        assert sched.state == TestState.STOPPING
        assert sched._stop_requested


def in_phase(phase: str, found: LaneSignal):
    return lambda **kwargs: found if kwargs["phase"] == phase else None


class TestFoundOutsideACoresOwnTest:
    """What shows about a core while another is tested, or after its own result was told."""

    TOLD = "machine check while core 0 was tested: corrected error, bank 1"

    @pytest.mark.req("RUN.found")
    def test_a_machine_check_naming_another_core_fails_that_core_whatever_its_own_test_says(self, tmp_path):
        sched = make_scheduler(tmp_path)
        told, ended, rounds = told_by(sched), [], []
        sched.on_test_complete.append(ended.append)
        sched.on_cycle_complete.append(rounds.append)
        ScriptedSupervisor.script = [while_the_kernel_logs(machine_check(17)), step_pass]
        results = sched.run()
        assert told == [
            ("found", 1, Outcome.OWN_CORE_MCE, self.TOLD),
            ("result", 0, Outcome.PASS, ""),
            ("result", 1, Outcome.PASS, ""),
        ]
        assert (ended, rounds) == ([{0: "passed", 1: "failed"}], [0])
        assert [len(results[core]) for core in (0, 1)] == [1, 1]
        status = sched.core_status[1]
        assert (status.state, status.errors, status.last_error) == ("failed", 1, self.TOLD)

    @pytest.mark.req("RUN.found")
    def test_it_is_told_while_the_other_core_s_test_still_runs(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        told, seen = told_by(sched), []

        def logs_and_goes_on(sup, lanes, config, duration):
            sup.kwargs["observed"].append(machine_check(1))
            sup.kwargs["hooks"].on_status(0, 1.0)
            seen.extend(told)
            sup.kwargs["hooks"].on_status(0, 2.0)
            return step_pass(sup, lanes, config, duration)

        ScriptedSupervisor.script = [logs_and_goes_on]
        sched.run()
        assert seen == [("found", 1, Outcome.OWN_CORE_MCE, self.TOLD)]
        assert [what for what, *_ in told] == ["found", "result"]

    @pytest.mark.req("RUN.found")
    def test_a_core_that_keeps_logging_is_told_once_in_each_test_it_logs_in(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0], cycle_count=3)
        told, notes = told_by(sched), []
        sched.on_note.append(notes.append)
        logged = [machine_check(cpu) for cpu in (1, 17, 1, 40, 40)]
        ScriptedSupervisor.script = [*[while_the_kernel_logs(*logged)] * 2, step_pass]
        sched.run()
        assert [(what, core) for what, core, *_ in told] == [*[("found", 1), ("result", 0)] * 2, ("result", 0)]
        assert len(notes) == 2

    @pytest.mark.req("RUN.found")
    def test_one_in_the_last_read_of_the_test_that_ends_the_run_is_told_with_no_test_time(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0], stop_on_error=True)
        times: list[tuple[int, float]] = []
        sched.on_core_found.append(lambda core, found: times.append((core, found.duration_seconds)))
        ScriptedSupervisor.script = [while_the_kernel_logs(machine_check(17), then=step_fail)]
        sched.run()
        assert times == [(1, 0.0)]

    @pytest.mark.req("RUN.found")
    def test_a_core_the_run_did_not_choose_is_failed_by_it_and_counts_no_round(self, tmp_path):
        sched = make_scheduler(tmp_path, topo=make_topo({0: (0, 16), 9: (9, 25)}), cores_to_test=[0])
        ended = []
        sched.on_test_complete.append(ended.append)
        ScriptedSupervisor.script = [while_the_kernel_logs(machine_check(25))]
        results = sched.run()
        assert ended == [{0: "passed", 9: "failed"}]
        assert (sched.core_status[9].ccd, sched.core_status[9].iterations) == (1, 0)
        assert list(results) == [0]

    @pytest.mark.req("RUN.found")
    def test_one_on_the_tested_core_is_that_core_s_own_result_and_no_finding_beside_it(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        told = told_by(sched)
        ScriptedSupervisor.script = [
            while_the_kernel_logs(machine_check(16), then=returns(Outcome.OWN_CORE_MCE, "MCE during stress"))
        ]
        sched.run()
        assert told == [("result", 0, Outcome.OWN_CORE_MCE, "MCE during stress")]

    @pytest.mark.req("RUN.found")
    def test_one_in_a_load_segment_that_the_stop_cuts_still_fails_its_core(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0], variable_load=True, variable_load_interval=0.1)
        told = told_by(sched)
        ScriptedSupervisor.script = [step_pass, while_the_kernel_logs(machine_check(17), then=stop_then_cut)]
        sched.run()
        assert [(what, core) for what, core, *_ in told] == [("found", 1)]

    @pytest.mark.req("RUN.found")
    def test_what_else_the_kernel_logs_fails_no_other_core(self, tmp_path):
        crashed = kernel.ProgramFault("wireplumber", 2884, cpu=17, core=1, message="segfault", raw_ts=0.0)
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        told = told_by(sched)
        ScriptedSupervisor.script = [while_the_kernel_logs(crashed)]
        sched.run()
        assert told == [("result", 0, Outcome.PASS, "")]

    @pytest.mark.req("RUN.found")
    def test_one_on_a_cpu_no_core_has_is_a_note_of_the_run(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        told, notes = told_by(sched), []
        sched.on_note.append(notes.append)
        ScriptedSupervisor.script = [while_the_kernel_logs(machine_check(40))]
        sched.run()
        assert notes == ["machine check on CPU 40, which no core of the topology has: corrected error, bank 1"]
        assert [what for what, *_ in told] == ["result"]

    @pytest.mark.req("RUN.found")
    @pytest.mark.parametrize("stop_on_error", [True, False])
    def test_it_ends_a_run_that_stops_at_the_first_error_at_once(self, tmp_path, stop_on_error):
        sched = make_scheduler(tmp_path, stop_on_error=stop_on_error)

        def logs_and_goes_on(sup, lanes, config, duration):
            sup.kwargs["observed"].append(machine_check(17))
            sup.kwargs["hooks"].on_status(0, 1.0)
            stopped = sup.kwargs["stop_event"].is_set()
            return (stop_then_cut if stopped else step_pass)(sup, lanes, config, duration)

        ended = []
        sched.on_test_complete.append(ended.append)
        ScriptedSupervisor.script = [logs_and_goes_on, step_pass]
        sched.run()
        assert ended == [{0: "pending" if stop_on_error else "passed", 1: "failed"}]
        assert len(ScriptedSupervisor.script) == (1 if stop_on_error else 0)

    @pytest.mark.req("RUN.found", "EC.G1.scheduler")
    @pytest.mark.parametrize("stop_on_error", [True, False])
    def test_one_in_the_last_read_of_a_load_cuts_the_tested_core_s_own_log_check(self, tmp_path, stop_on_error):
        sched = make_scheduler(tmp_path, cores_to_test=[0], stop_on_error=stop_on_error)
        ended = []
        sched.on_test_complete.append(ended.append)
        ScriptedSupervisor.script = [while_the_kernel_logs(machine_check(17))]
        sched.run()
        assert ended == [{0: "pending" if stop_on_error else "passed", 1: "failed"}]

    @pytest.mark.req("RUN.found")
    @pytest.mark.parametrize("phase", ["late machine checks", "inter-core idle", "idle stability"])
    def test_one_in_an_idle_watch_is_told_at_once_and_ends_a_run_that_stops_at_the_first_error(
        self, tmp_path, monkeypatch, phase
    ):
        long = 30.0
        asks = {"inter-core idle": {"idle_between_cores": long}, "idle stability": {"idle_stability_test": long}}
        monkeypatch.setattr(scheduler_mod, "Sensors", sensors_at(40.0))
        monkeypatch.setattr(kernel, "mce_settle_s", lambda: long if phase == "late machine checks" else 0.0)
        logged: list = []
        monkeypatch.setattr(
            kernel.ErrorDetector,
            "read_new",
            lambda self, final=False: kernel.KernelRead((logged.pop(),) if logged else (), None),
        )
        sched = make_scheduler(tmp_path, cores_to_test=[0], stop_on_error=True, **asks.get(phase, {}))
        sched.on_phase_change.append(lambda core, now: logged.append(machine_check(17)) if now == phase else None)
        told = told_by(sched)
        ScriptedSupervisor.script = [step_pass]
        start = time.monotonic()
        sched.run()
        assert time.monotonic() - start < 5.0
        own = [("result", 0, Outcome.PASS, "")] if phase == "inter-core idle" else []
        assert told == [("found", 1, Outcome.OWN_CORE_MCE, self.TOLD), *own]

    @pytest.mark.req("RUN.found")
    @pytest.mark.parametrize(
        ("phase", "asks"),
        [
            ("late machine checks", {}),
            ("inter-core idle", {"idle_between_cores": 1.0}),
            ("idle stability", {"idle_stability_test": 1.0}),
            ("idle transition", {"variable_load": True, "variable_load_interval": 0.1}),
        ],
    )
    def test_it_is_found_in_every_idle_watch_too(self, tmp_path, monkeypatch, phase, asks):
        def logs(**kwargs):
            if kwargs["phase"] == phase:
                kwargs["observed"].append(machine_check(17))
                kwargs["on_read"]()
            kwargs["stop_event"].wait(kwargs["duration"] if phase == "idle transition" else 0)

        monkeypatch.setattr(execution, "watch_idle", logs)
        sched = make_scheduler(tmp_path, cores_to_test=[0], **asks)
        told = told_by(sched)
        ScriptedSupervisor.script = [step_pass] * 9
        sched.run()
        assert {(what, core) for what, core, *_ in told} == {("result", 0), ("found", 1)}
        assert sched.core_status[0].state == "passed"

    @pytest.mark.req("RUN.pause")
    @pytest.mark.parametrize(
        ("step", "own", "errors"),
        [
            (step_fail, ("result", 0, Outcome.COMPUTATION, "mprime error: FATAL ERROR"), 2),
            (returns(Outcome.NOT_STARTED, "launch refused"), ("result", 0, Outcome.NOT_STARTED, "launch refused"), 1),
        ],
        ids=["a failure", "no verdict"],
    )
    def test_a_result_that_is_no_pass_is_told_before_the_pause_and_what_the_pause_shows_beside_it(
        self, tmp_path, monkeypatch, step, own, errors
    ):
        told, before = [], []

        def pause(**kwargs):
            if kwargs["phase"] != "inter-core idle":
                return None
            before.extend(told)
            return LaneSignal(Outcome.OWN_CORE_MCE, "MCE during inter-core idle: bang")

        monkeypatch.setattr(execution, "watch_idle", pause)
        sched = make_scheduler(tmp_path, cores_to_test=[0], idle_between_cores=1.0)
        told = told_by(sched)
        ScriptedSupervisor.script = [step]
        sched.run()
        assert before == [own]
        assert told == [own, ("found", 0, Outcome.OWN_CORE_MCE, "MCE during inter-core idle: bang")]
        status = sched.core_status[0]
        assert (status.state, status.errors, status.iterations) == ("failed", errors, 1)

    @pytest.mark.req("RUN.pause")
    @pytest.mark.parametrize(
        ("own", "late", "outcome", "detail"),
        [
            (Outcome.STALL, Outcome.OWN_CORE_MCE, Outcome.OWN_CORE_MCE, "MCE late; also: why"),
            (Outcome.THERMAL, Outcome.UNATTRIBUTED_MCE, Outcome.THERMAL, "why; also: MCE late"),
            (Outcome.KERNEL_TROUBLE, Outcome.KERNEL_TROUBLE, Outcome.KERNEL_TROUBLE, "why; also: MCE late"),
            (Outcome.THERMAL, Outcome.UNVERIFIED, Outcome.THERMAL, "why; also: MCE late"),
            (Outcome.UNVERIFIED, Outcome.UNVERIFIED, Outcome.UNVERIFIED, "why"),
        ],
    )
    def test_a_test_without_a_verdict_is_watched_once_more_and_the_stronger_finding_decides(
        self, tmp_path, monkeypatch, own, late, outcome, detail
    ):
        monkeypatch.setattr(execution, "watch_idle", in_phase("late machine checks", LaneSignal(late, "MCE late")))
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        told = told_by(sched)
        ScriptedSupervisor.script = [returns(own, "why")]
        sched.run()
        assert told == [("result", 0, outcome, detail)]

    @pytest.mark.req("RUN.pause")
    @pytest.mark.parametrize(
        ("step", "told", "errors"),
        [
            (returns(Outcome.UNVERIFIED, "log unread in the load"), [], 0),
            (step_fail, [("found", 0, Outcome.UNVERIFIED, "log unread in the pause")], 1),
        ],
        ids=["it could not be read in the load either", "the load failed"],
    )
    def test_a_log_that_stays_unread_through_the_pause_is_told_once(self, tmp_path, monkeypatch, step, told, errors):
        unread = LaneSignal(Outcome.UNVERIFIED, "log unread in the pause")
        monkeypatch.setattr(execution, "watch_idle", in_phase("inter-core idle", unread))
        sched = make_scheduler(tmp_path, cores_to_test=[0], idle_between_cores=1.0)
        seen = told_by(sched)
        ScriptedSupervisor.script = [step]
        sched.run()
        assert seen[1:] == told
        assert (sched.core_status[0].errors, sched.core_status[0].state) == (errors, sched.core_status[0].so_far)

    @pytest.mark.req("RUN.pause")
    def test_heat_ends_every_idle_watch_but_the_log_check(self, tmp_path, monkeypatch):
        given: list[tuple] = []

        def watch(**kwargs):
            given.append((kwargs["phase"], kwargs["thermal"]))
            kwargs["stop_event"].wait(kwargs["duration"] if kwargs["phase"] == "idle transition" else 0)

        monkeypatch.setattr(execution, "watch_idle", watch)
        phases = {"variable_load": True, "variable_load_interval": 0.1, "idle_stability_test": 1.0}
        sched = make_scheduler(tmp_path, cores_to_test=[0], idle_between_cores=1.0, **phases)
        ScriptedSupervisor.script = [step_pass] * 9
        sched.run()
        heat = sched._thermal
        assert dict(given) == {
            "idle transition": heat,
            "idle stability": heat,
            "late machine checks": None,
            "inter-core idle": heat,
        }

    @pytest.mark.req("RUN.pause")
    def test_the_heat_that_ended_a_load_does_not_cut_the_log_check_after_it(self, tmp_path, monkeypatch):
        monkeypatch.setattr(scheduler_mod, "Sensors", sensors_at(104.0))
        monkeypatch.setattr(kernel, "mce_settle_s", lambda: 30.0)
        reads = iter([(), (), (machine_check(0),)])
        monkeypatch.setattr(
            kernel.ErrorDetector, "read_new", lambda self, final=False: kernel.KernelRead(next(reads, ()), None)
        )
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        told = told_by(sched)
        ScriptedSupervisor.script = [returns(Outcome.THERMAL, "too hot")]
        sched.run()
        said = "MCE during late machine checks: corrected error, bank 1; also: too hot"
        assert told == [("result", 0, Outcome.OWN_CORE_MCE, said)]


class TestTheMachineCheckPollOfARun:
    @pytest.mark.req("RUN.poll")
    def test_what_the_kernel_had_found_before_the_run_is_a_note_and_fails_no_core(self, tmp_path, monkeypatch, caplog):
        without_its_last_line = [machine_check(0, "corrected error, bank 5")]
        monkeypatch.setattr(
            kernel.ErrorDetector,
            "read_new",
            lambda self, final=False: kernel.KernelRead(
                (without_its_last_line.pop(),) if without_its_last_line and final else (), None
            ),
        )
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        told, notes = told_by(sched), []
        sched.on_note.append(notes.append)
        ScriptedSupervisor.script = [step_pass]
        with caplog.at_level(logging.INFO, logger=scheduler_mod.log.name):
            sched.run()
        assert notes == ["before the run: corrected error, bank 5"]
        assert notes[0] in caplog.messages
        assert told == [("result", 0, Outcome.PASS, "")]

    @pytest.mark.req("RUN.poll")
    def test_a_stop_asked_before_the_run_has_begun_counts(self, tmp_path):
        sched = make_scheduler(tmp_path)
        ScriptedSupervisor.script = [step_pass, step_pass]
        sched.stop()
        assert sched.run() == {0: [], 1: []}
        assert len(ScriptedSupervisor.script) == 2

    @pytest.mark.req("RUN.poll")
    def test_the_kernel_log_is_opened_before_the_poll_is_raised(self, tmp_path, monkeypatch):
        order: list[str] = []

        @contextlib.contextmanager
        def poll(_say, _wait):
            order.append("raised")
            yield ()

        monkeypatch.setattr(kernel, "hand_run_mce_poll", poll)
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        monkeypatch.setattr(sched.detector, "reset", lambda: order.append("opened"))
        ScriptedSupervisor.script = [step_pass]
        sched.run()
        assert order == ["opened", "raised"]

    @pytest.mark.req("RUN.poll")
    def test_a_stop_ends_the_wait_before_the_first_core_and_nothing_is_tested(self, tmp_path, monkeypatch):
        waits: list[bool] = []

        @contextlib.contextmanager
        def poll(say, wait):
            threading.Timer(0.05, sched.stop).start()
            waits.append(wait(30.0))
            yield ()

        monkeypatch.setattr(kernel, "hand_run_mce_poll", poll)
        sched = make_scheduler(tmp_path)
        ended = []
        sched.on_test_complete.append(ended.append)
        ScriptedSupervisor.script = [step_pass, step_pass]
        start = time.monotonic()
        sched.run()
        assert time.monotonic() - start < 5.0
        assert (waits, ended, len(ScriptedSupervisor.script)) == ([True], [{0: "pending", 1: "pending"}], 2)

    @pytest.mark.req("RUN.poll")
    def test_a_run_goes_inside_a_raised_poll_and_tells_what_is_said_of_it(self, tmp_path, monkeypatch):
        events: list[str] = []

        @contextlib.contextmanager
        def poll(say, _wait):
            say("raised")
            yield
            say("back")

        monkeypatch.setattr(kernel, "hand_run_mce_poll", poll)
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        sched.on_note.append(events.append)
        sched.on_core_finish.append(lambda core, result: events.append("tested"))
        ScriptedSupervisor.script = [step_pass]
        sched.run()
        assert events == ["raised", "tested", "back"]


class TestIdleComposition:
    @pytest.mark.req("EC.G1.scheduler")
    def test_a_record_logged_one_poll_after_a_core_s_last_phase_fails_that_core(self, tmp_path, monkeypatch):
        found = LaneSignal(Outcome.OWN_CORE_MCE, "MCE during late machine checks: bang")
        watched = []

        def watch(**kwargs):
            watched.append((kwargs["phase"], kwargs["cpus"], kwargs["duration"]))
            return found if kwargs["phase"] == "late machine checks" else None

        monkeypatch.setattr(execution, "watch_idle", watch)
        monkeypatch.setattr(kernel, "mce_settle_s", lambda: 6.0)
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        ScriptedSupervisor.script = [step_pass]
        results = sched.run()
        assert results[0][0].outcome is Outcome.OWN_CORE_MCE
        assert watched == [("late machine checks", sched.topology.cores[0].logical_cpus, 6.0)]

    def test_a_failed_core_is_not_watched_again_after_its_test(self, tmp_path, monkeypatch):
        watched = []
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: watched.append(kwargs["phase"]))
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        ScriptedSupervisor.script = [step_fail]
        sched.run()
        assert watched == []

    def test_inter_core_idle_runs_between_cores(self, tmp_path, monkeypatch):
        calls: list[str] = []

        def fake_idle(**kwargs):
            calls.append(kwargs["phase"])
            return None

        monkeypatch.setattr(execution, "watch_idle", fake_idle)
        sched = make_scheduler(tmp_path, idle_between_cores=0.01)
        ScriptedSupervisor.script = [step_pass, step_pass]
        sched.run()
        assert calls == ["late machine checks", "inter-core idle", "late machine checks", "inter-core idle"]

    @pytest.mark.req("RUN.pause")
    def test_a_machine_check_in_the_pause_after_a_core_fails_that_core(self, tmp_path, monkeypatch):
        found = LaneSignal(Outcome.OWN_CORE_MCE, "MCE during inter-core idle: bang")
        monkeypatch.setattr(execution, "watch_idle", in_phase("inter-core idle", found))
        sched = make_scheduler(tmp_path, cores_to_test=[0], idle_between_cores=0.01)
        ScriptedSupervisor.script = [step_pass]
        told = []
        sched.on_core_finish.append(lambda core, result: told.append((core, result.outcome, result.detail)))
        sched.run()
        assert told == [(0, Outcome.OWN_CORE_MCE, "MCE during inter-core idle: bang")]
        status = sched.core_status[0]
        assert (status.state, status.errors, status.last_error) == ("failed", 1, "MCE during inter-core idle: bang")

    HEAT = "CPU temperature exceeded 95.0 C safety limit during inter-core idle"

    @pytest.mark.req("RUN.pause")
    @pytest.mark.parametrize(
        ("step", "told", "state"),
        [
            (step_pass, [("result", 0, Outcome.THERMAL, HEAT)], "unjudged"),
            (
                step_fail,
                [
                    ("result", 0, Outcome.COMPUTATION, "mprime error: FATAL ERROR"),
                    ("found", 0, Outcome.THERMAL, HEAT),
                ],
                "failed",
            ),
        ],
        ids=["after a pass", "after a failure"],
    )
    def test_heat_in_the_pause_ends_the_run_and_the_core_says_so(self, tmp_path, monkeypatch, step, told, state):
        found = LaneSignal(Outcome.THERMAL, self.HEAT)
        monkeypatch.setattr(execution, "watch_idle", in_phase("inter-core idle", found))
        sched = make_scheduler(tmp_path, idle_between_cores=0.01)
        seen = told_by(sched)
        ScriptedSupervisor.script = [step]
        results = sched.run()
        assert seen == told
        assert (sched.core_status[0].state, sched.core_status[0].last_error) == (state, self.HEAT)
        assert results[1] == []

    @pytest.mark.req("RUN.pause")
    def test_an_error_in_the_pause_after_a_failure_goes_on_to_the_next_core(self, tmp_path, monkeypatch):
        found = LaneSignal(Outcome.OWN_CORE_MCE, "MCE during inter-core idle: bang")
        monkeypatch.setattr(execution, "watch_idle", in_phase("inter-core idle", found))
        sched = make_scheduler(tmp_path, idle_between_cores=0.01)
        ScriptedSupervisor.script = [step_fail, step_pass]
        results = sched.run()
        assert [result.outcome for result in results[0]] == [Outcome.COMPUTATION]
        assert [result.outcome for result in results[1]] == [Outcome.OWN_CORE_MCE]

    @pytest.mark.req("RUN.pause")
    def test_no_pause_follows_the_core_that_ends_the_run(self, tmp_path, monkeypatch):
        watched = []
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: watched.append(kwargs["phase"]))
        sched = make_scheduler(tmp_path, idle_between_cores=0.01, stop_on_error=True)
        ScriptedSupervisor.script = [step_fail]
        sched.run()
        assert watched == []

    @pytest.mark.req("RUN.pause")
    def test_a_stop_in_the_pause_keeps_the_pass_of_the_test_before_it(self, tmp_path, monkeypatch):
        sched = make_scheduler(tmp_path, idle_between_cores=0.01)

        def stop_in_the_pause(**kwargs):
            if kwargs["phase"] == "inter-core idle":
                sched.stop()

        monkeypatch.setattr(execution, "watch_idle", stop_in_the_pause)
        ScriptedSupervisor.script = [step_pass]
        results = sched.run()
        assert [result.outcome for result in results[0]] == [Outcome.PASS]
        assert results[1] == []

    @pytest.mark.req("RUN.pause")
    def test_the_pause_is_no_part_of_the_core_s_test_time(self, tmp_path, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(scheduler_mod, "time", SimpleNamespace(monotonic=lambda: now[0]))

        def test_for_ten(sup, lanes, config, duration):
            now[0] += 10.0
            return {one.core_id: ok(one.core_id) for one in lanes}

        def rest_for_five(**kwargs):
            now[0] += 5.0 if kwargs["phase"] == "inter-core idle" else 0.0

        monkeypatch.setattr(execution, "watch_idle", rest_for_five)
        sched = make_scheduler(tmp_path, cores_to_test=[0], idle_between_cores=5.0)
        ScriptedSupervisor.script = [test_for_ten]
        assert (sched.run()[0][0].duration_seconds, sched.core_status[0].elapsed_seconds) == (10.0, 10.0)

    def test_an_idle_stability_error_fails_the_core(self, tmp_path, monkeypatch):
        found = LaneSignal(Outcome.OWN_CORE_MCE, "MCE during idle stability: bang")
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: found)
        sched = make_scheduler(tmp_path, cores_to_test=[0], idle_stability_test=0.01)
        ScriptedSupervisor.script = [step_pass]
        results = sched.run()
        assert results[0][0].outcome is Outcome.OWN_CORE_MCE
        assert results[0][0].detail == "MCE during idle stability: bang"

    def test_a_quiet_idle_stability_keeps_the_pass(self, tmp_path, monkeypatch):
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: None)
        sched = make_scheduler(tmp_path, cores_to_test=[0], idle_stability_test=0.01)
        ScriptedSupervisor.script = [step_pass]
        results = sched.run()
        assert [result.outcome for result in results[0]] == [Outcome.PASS]
        assert sched.core_status[0].state == "passed"

    def test_an_idle_phase_failure_keeps_its_own_outcome(self, tmp_path, monkeypatch):
        found = LaneSignal(Outcome.UNATTRIBUTED_MCE, "Machine check without core attribution during idle stability")
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: found)
        sched = make_scheduler(tmp_path, idle_stability_test=0.01)
        ScriptedSupervisor.script = [step_pass]
        results = sched.run()
        assert results[0][0].outcome is Outcome.UNATTRIBUTED_MCE
        assert results[1] == []


class TestVariableLoadComposition:
    def test_a_variable_segment_failure_is_attributed(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0], variable_load=True, variable_load_interval=0.1)
        ScriptedSupervisor.script = [step_pass, step_fail]
        results = sched.run()
        assert results[0][0].outcome is Outcome.COMPUTATION
        assert "FATAL" in results[0][0].detail

    def test_a_variable_phase_too_short_for_one_segment_is_no_work_done(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0], variable_load=True, stop_on_error=True)
        ScriptedSupervisor.script = [step_pass]
        results = sched.run()
        assert results[0][0].outcome is Outcome.NO_WORK_DONE
        assert "no work done" in results[0][0].detail
        assert sched._stop_requested

    def test_a_clean_variable_phase_keeps_the_pass(self, tmp_path, monkeypatch):
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: None)
        sched = make_scheduler(tmp_path, cores_to_test=[0], variable_load=True, variable_load_interval=0.02)

        def quick_pass(sup, lanes, config, duration):
            time.sleep(0.05)
            return {one.core_id: ok(one.core_id) for one in lanes}

        ScriptedSupervisor.script = [step_pass] + [quick_pass] * 40
        sched.config.seconds_per_core = 0.3
        results = sched.run()
        assert results[0][0].outcome is Outcome.PASS

    @pytest.mark.req("VERDICT.42")
    def test_a_pass_keeps_its_note_through_the_phases_after_its_load(self, tmp_path, monkeypatch):
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: time.sleep(kwargs["duration"]))
        later = {"variable_load": True, "variable_load_interval": 0.1, "idle_stability_test": 0.01}
        sched = make_scheduler(tmp_path, cores_to_test=[0], **later)
        ScriptedSupervisor.script = [returns(Outcome.PASS, "others took 18%"), *[step_pass] * 3]
        [passed] = sched.run()[0]
        assert (passed.outcome, passed.detail) == (Outcome.PASS, "others took 18%")

    def test_an_idle_transition_failure_keeps_its_outcome(self, tmp_path, monkeypatch):
        found = LaneSignal(Outcome.UNATTRIBUTED_MCE, "Machine check without core attribution during idle transition")
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: found)
        sched = make_scheduler(tmp_path, cores_to_test=[0], variable_load=True, variable_load_interval=0.1)
        ScriptedSupervisor.script = [step_pass, step_pass]
        results = sched.run()
        assert results[0][0].outcome is Outcome.UNATTRIBUTED_MCE

    def test_a_stop_during_the_variable_phase_is_cut_short_not_a_pass(self, tmp_path, monkeypatch):
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: None)
        sched = make_scheduler(tmp_path, variable_load_interval=0.02)
        ScriptedSupervisor.script = [pass_then_stop]
        result = sched._run_variable_load(sched._lane_for(0), 1.0)
        assert result.outcome is Outcome.CUT_SHORT

    def test_the_variable_phase_never_launches_a_sliver_segment(self, tmp_path, monkeypatch):
        def idle(**kwargs):
            time.sleep(kwargs["duration"])

        monkeypatch.setattr(execution, "watch_idle", idle)
        sched = make_scheduler(tmp_path, cores_to_test=[0], variable_load_interval=0.4)
        segments: list[float] = []

        def timed_pass(sup, lanes, config, duration):
            segments.append(duration)
            time.sleep(duration)
            return {one.core_id: ok(one.core_id) for one in lanes}

        ScriptedSupervisor.script = [timed_pass] * 5
        sched._run_variable_load(sched._lane_for(0), 1.0)
        assert segments
        assert min(segments) >= 0.4


class TestAStopBeforeTheLastPhase:
    def test_a_core_whose_test_was_cut_short_is_not_shown_as_tested_while_the_next_one_is(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0, 1])
        shown = []

        def looks_at_the_other(sup, lanes, config, duration):
            shown.append([sched.core_status[core].state for core in (0, 1)])
            return step_pass(sup, lanes, config, duration)

        ScriptedSupervisor.script = [lambda *_: {0: cut(0)}, looks_at_the_other]
        sched.run()
        assert shown == [["pending", "testing"]]

    def test_a_stop_during_idle_stability_leaves_the_core_without_a_verdict(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(scheduler_mod, "Sensors", sensors_at(40.0))
        sched = make_scheduler(tmp_path, cores_to_test=[0], idle_stability_test=10.0)
        ScriptedSupervisor.script = [step_pass]
        timers: list[threading.Timer] = []

        def stop_into_the_idle(core_id, phase):
            if phase == "idle stability":
                timers.append(threading.Timer(0.5, sched.stop))
                timers[-1].start()

        finished: list[StressResult] = []
        sched.on_phase_change.append(stop_into_the_idle)
        sched.on_core_finish.append(lambda core_id, result: finished.append(result))
        start = time.monotonic()
        with caplog.at_level(logging.INFO, logger=scheduler_mod.log.name):
            results = sched.run()
        assert len(timers) == 1
        assert time.monotonic() - start < 5.0
        assert results[0] == []
        assert finished == []
        assert sched.core_status[0].state == "pending"
        assert any("idle stability phase stopped before its end" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        ("later", "skipped"),
        [
            ({"variable_load": True, "idle_stability_test": 5.0}, "variable load"),
            ({"variable_load": True}, "variable load"),
            ({"idle_stability_test": 5.0}, "idle stability"),
        ],
    )
    def test_a_stop_that_skips_the_later_phases_leaves_the_core_without_a_verdict(
        self, tmp_path, caplog, later, skipped
    ):
        sched = make_scheduler(tmp_path, cores_to_test=[0], variable_load_interval=0.1, **later)
        phases = []
        sched.on_phase_change.append(lambda _, phase: phases.append(phase))
        ScriptedSupervisor.script = [pass_then_stop]
        with caplog.at_level(logging.INFO, logger=scheduler_mod.log.name):
            results = sched.run()
        assert results[0] == []
        assert sched.core_status[0].state == "pending"
        assert any(f"{skipped} phase stopped before its end" in r.getMessage() for r in caplog.records)
        assert phases == ["stress"]

    @pytest.mark.req("EC.G1.stop")
    def test_a_stop_that_cuts_the_log_check_leaves_the_core_without_a_verdict(self, tmp_path, caplog):
        sched = make_scheduler(tmp_path, cores_to_test=[0])
        ScriptedSupervisor.script = [pass_then_stop]
        with caplog.at_level(logging.INFO, logger=scheduler_mod.log.name):
            results = sched.run()
        assert results[0] == []
        assert sched.core_status[0].state == "pending"
        assert any("late machine checks phase stopped before its end" in r.getMessage() for r in caplog.records)

    @pytest.mark.req("EC.G1.stop")
    @pytest.mark.parametrize(
        ("phase", "asks"), [("late machine checks", {}), ("idle stability", {"idle_stability_test": 5.0})]
    )
    def test_an_error_found_in_a_watch_the_stop_cuts_still_fails_the_core(self, tmp_path, monkeypatch, phase, asks):
        found = LaneSignal(Outcome.OWN_CORE_MCE, "MCE late")
        monkeypatch.setattr(execution, "watch_idle", in_phase(phase, found))
        sched = make_scheduler(tmp_path, cores_to_test=[0], **asks)
        ScriptedSupervisor.script = [pass_then_stop]
        assert [result.outcome for result in sched.run()[0]] == [Outcome.OWN_CORE_MCE]

    @pytest.mark.req("EC.G1.stop")
    def test_a_stop_in_the_log_check_keeps_a_result_that_was_no_pass(self, tmp_path):
        def stalls_then_stops(sup, lanes, config, duration):
            sup.kwargs["stop_event"].set()
            return returns(Outcome.STALL, "no work")(sup, lanes, config, duration)

        sched = make_scheduler(tmp_path, cores_to_test=[0])
        ScriptedSupervisor.script = [stalls_then_stops]
        assert [(result.outcome, result.detail) for result in sched.run()[0]] == [(Outcome.STALL, "no work")]

    @pytest.mark.req("EC.G1.stop")
    @pytest.mark.parametrize(
        ("outcome", "state", "rounds"), [(Outcome.CUT_SHORT, "passed", 1), (Outcome.DID_NOT_STOP, "unjudged", 2)]
    )
    def test_a_stop_takes_the_pass_of_an_earlier_round_only_with_a_result_that_was_not_cut_short(
        self, tmp_path, outcome, state, rounds
    ):
        def ends_as_the_user_stops(sup, lanes, config, duration):
            sup.kwargs["stop_event"].set()
            return returns(outcome, "killed 3.0 s after SIGTERM")(sup, lanes, config, duration)

        sched = make_scheduler(tmp_path, cores_to_test=[0], cycle_count=2)
        ScriptedSupervisor.script = [step_pass, ends_as_the_user_stops]
        results = sched.run()
        assert (sched.core_status[0].state, len(results[0])) == (state, rounds)


class TestSignalMarshallingAudit:
    """PySide6 cannot copy-convert dict/list Signals across QThread boundaries."""

    def test_no_signal_dict_in_codebase(self):
        src_dir = Path(__file__).parent.parent / "src"
        violations = []
        for py_file in src_dir.rglob("*.py"):
            for i, line in enumerate(py_file.read_text().splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if "Signal(dict)" in line or "Signal(list)" in line:
                    violations.append(f"{py_file.relative_to(src_dir)}:{i}: {line.strip()}")
        assert violations == [], (
            "Found Signal(dict) or Signal(list) — these crash across QThread boundaries.\n" + "\n".join(violations)
        )


class TestStopThreadSafety:
    def test_stop_from_another_thread_ends_a_running_cycle(self, tmp_path):
        sched = make_scheduler(tmp_path, cores_to_test=[0, 1])

        def slow_pass(sup, lanes, config, duration):
            for _ in range(200):
                if sup.kwargs["stop_event"].is_set():
                    return {one.core_id: cut(one.core_id) for one in lanes}
                time.sleep(0.01)
            return {one.core_id: ok(one.core_id) for one in lanes}

        ScriptedSupervisor.script = [slow_pass, slow_pass]
        runner = threading.Thread(target=sched.run)
        runner.start()
        time.sleep(0.05)
        sched.stop()
        runner.join(timeout=5)
        assert not runner.is_alive()
        assert sched.state == TestState.FINISHED

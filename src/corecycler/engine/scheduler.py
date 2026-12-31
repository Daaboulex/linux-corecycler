"""Per-core cycling orchestration over the one supervised execution engine."""

from __future__ import annotations

import copy
import logging
import threading
import time
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import TYPE_CHECKING

from corecycler.config.paths import resolve_work_dir
from corecycler.engine import detector as kernel
from corecycler.engine import execution
from corecycler.engine.backends.base import LaneSignal, Outcome, OutcomeKind, StressResult, joint_verdict
from corecycler.engine.detector import CoreMachineCheck, ErrorDetector, KernelEvent
from corecycler.engine.execution import Lane, SuperviseHooks, Supervisor, ThermalWatch
from corecycler.monitor.hwmon import Sensors

if TYPE_CHECKING:
    from pathlib import Path

    from corecycler.engine.backends.base import StressBackend, StressConfig

    from .topology import CPUTopology

log = logging.getLogger(__name__)

LATE_RECORDS = "late machine checks"
STATE_OF: dict[bool | None, str] = {True: "passed", False: "failed", None: "unjudged"}


class TestState(Enum):
    __test__ = False
    IDLE = auto()
    RUNNING = auto()
    STOPPING = auto()
    FINISHED = auto()


@dataclass(slots=True)
class CoreTestStatus:
    """A core as it is now, `state` being "testing" while its test runs, and what its finished rounds say `so_far`."""

    core_id: int
    ccd: int | None = None
    state: str = "pending"
    so_far: str = "pending"
    iterations: int = 0
    errors: int = 0
    last_error: str | None = None
    elapsed_seconds: float = 0.0
    current_fft: int | None = None
    current_phase: str = ""


@dataclass(slots=True)
class SchedulerConfig:
    seconds_per_core: int = 360
    cores_to_test: list[int] | None = None
    stop_on_error: bool = False
    cycle_count: int = 1
    poll_interval: float = 1.0
    max_temperature: float = 95.0
    over_temp_grace_seconds: float = 3.0
    over_temp_hard_margin: float = 8.0
    stall_timeout: float = 30.0
    require_thermal_sensor: bool = False
    variable_load: bool = False
    variable_load_interval: float = 15.0
    idle_between_cores: float = 0.0
    idle_stability_test: float = 0.0


class CoreScheduler:
    """Cycles through cores, one supervised contained lane per test."""

    def __init__(
        self,
        topology: CPUTopology,
        backend: StressBackend,
        stress_config: StressConfig,
        scheduler_config: SchedulerConfig,
        work_dir: Path | None = None,
    ) -> None:
        self.topology = topology
        self.backend = backend
        self.stress_config = copy.copy(stress_config)
        self._requested_threads = max(1, self.stress_config.threads)
        self.config = scheduler_config
        self.work_dir = work_dir or resolve_work_dir()
        self.detector = ErrorDetector()

        self.state = TestState.IDLE
        self.results: dict[int, list[StressResult]] = {}
        self.observed: list[KernelEvent] = []
        self.core_status: dict[int, CoreTestStatus] = {}
        self._core_of = {cpu: core.core_id for core in topology.cores.values() for cpu in core.logical_cpus}
        self._verdicts: dict[int, list[bool | None]] = {}
        self._named_beside: set[int | None] = set()
        self._current_core: int | None = None
        self._current_cycle: int = 0
        self._core_started: float
        self._stop_event = threading.Event()
        self._thermal = ThermalWatch.for_config(scheduler_config)
        self._sensors = Sensors()

        self.on_core_start: list = []
        self.on_core_finish: list = []
        self.on_core_found: list = []
        self.on_note: list = []
        self.on_status_update: list = []
        self.on_cycle_complete: list = []
        self.on_test_complete: list = []
        self.on_thermal_throttle: list = []
        self.on_stall_detected: list = []
        self.on_phase_change: list = []

        self._init_core_status()

    def _init_core_status(self) -> None:
        for core_id in self._get_test_cores():
            core_info = self.topology.cores.get(core_id)
            self.core_status[core_id] = CoreTestStatus(
                core_id=core_id,
                ccd=core_info.ccd if core_info else None,
            )
            self.results[core_id] = []

    def _get_test_cores(self) -> list[int]:
        if self.config.cores_to_test is not None:
            return sorted(self.config.cores_to_test)
        return sorted(self.topology.cores.keys())

    def run(self) -> dict[int, list[StressResult]]:
        """Run every round over every chosen core. Blocks until the last is done or a stop."""
        self.state = TestState.RUNNING
        self.detector.reset()
        with kernel.hand_run_mce_poll(self._note, self._stop_event.wait):
            return self._run_rounds()

    def _run_rounds(self) -> dict[int, list[StressResult]]:
        self._thermal = ThermalWatch.for_config(self.config)

        cores = self._get_test_cores()
        try:
            for event in self.detector.read_new(final=True).events:
                self._note(f"before the run: {event.message}")
            for cycle in range(self.config.cycle_count):
                self._current_cycle = cycle
                if self._stop_event.is_set():
                    break
                for core_id in cores:
                    if self._stop_event.is_set():
                        break
                    self._test_core(core_id, cycle)
                if all(len(self.results[core_id]) > cycle for core_id in cores):
                    for cb in self.on_cycle_complete:
                        cb(cycle)
        finally:
            self.detector.close()
            self.state = TestState.FINISHED
            for status in self.core_status.values():
                if status.state == "testing":
                    self._settle(status)
            for cb in self.on_test_complete:
                cb({core_id: status.so_far for core_id, status in self.core_status.items()})
        return self.results

    def stop(self) -> None:
        self._stop_event.set()
        self.state = TestState.STOPPING

    force_stop = stop

    @property
    def _stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def _supervisor(self, phase: str, *, stall_timeout: float | None = None) -> Supervisor:
        return Supervisor(
            backend=self.backend,
            detector=self.detector,
            thermal=self._thermal,
            sensors=self._sensors.read,
            stop_event=self._stop_event,
            observed=self.observed,
            settle_s=0.0,
            poll_interval=self.config.poll_interval,
            stall_timeout=stall_timeout or self.config.stall_timeout,
            phase=phase,
            hooks=SuperviseHooks(
                on_status=self._hook_status,
                on_stall=self._hook_stall,
                on_thermal=self._hook_thermal,
            ),
        )

    def _note(self, text: str) -> None:
        log.info("%s", text)
        for cb in self.on_note:
            cb(text)

    def _tell(self, status: CoreTestStatus) -> None:
        for cb in self.on_status_update:
            cb(status.core_id, status)

    def _hook_status(self, core_id: int, _since_launch: float) -> None:
        self._charge_other_cores()
        status = self.core_status.get(core_id)
        if status is None:
            return
        status.elapsed_seconds = time.monotonic() - self._core_started
        self._tell(status)

    def _hook_stall(self, core_id: int) -> None:
        log.warning("Stall detected on core %d: near-zero usage", core_id)
        for cb in self.on_stall_detected:
            cb(core_id)

    def _hook_thermal(self, temperature: float) -> None:
        log.warning(
            "CPU temperature %.1f C exceeds safety limit %.1f C — stopping test",
            temperature,
            self.config.max_temperature,
        )
        for cb in self.on_thermal_throttle:
            cb(temperature)

    def _set_phase(self, core_id: int, phase: str) -> None:
        if self._stop_event.is_set():
            return
        status = self.core_status[core_id]
        status.current_phase = phase
        for cb in self.on_phase_change:
            cb(core_id, phase)
        self._tell(status)

    def _settle(self, status: CoreTestStatus) -> None:
        status.state = status.so_far
        status.current_phase = ""
        self._tell(status)

    def _ends_run(self, outcome: Outcome) -> bool:
        return outcome.kind is OutcomeKind.ENVIRONMENT or (self.config.stop_on_error and outcome is not Outcome.PASS)

    def _lane_for(self, core_id: int) -> Lane | None:
        core_info = self.topology.cores.get(core_id)
        if not core_info or not core_info.logical_cpus:
            return None
        cpus = tuple(core_info.logical_cpus)
        return Lane(
            core_id=core_id,
            cpus=cpus[: self._requested_threads],
            work_dir=self.work_dir / f"core_{core_id}",
            shares_core=cpus[self._requested_threads :],
        )

    def _test_core(self, core_id: int, cycle: int) -> None:
        self._current_core = core_id
        self._named_beside.clear()
        status = self.core_status[core_id]
        status.state = "testing"
        status.elapsed_seconds = 0.0
        for cb in self.on_core_start:
            cb(core_id, cycle)

        lane = self._lane_for(core_id)
        if lane is None:
            status.state = "skipped"
            return

        self._core_started = time.monotonic()
        self._set_phase(core_id, "stress")
        supervisor = self._supervisor(f"stress (CPU {lane.cpu_list})")
        result = self._load(supervisor, lane, float(self.config.seconds_per_core))
        if result.passed and self.config.variable_load:
            varied = self._run_variable_load(lane, self.config.seconds_per_core / 3.0)
            result = result if varied.passed else varied
        if result.passed and self.config.idle_stability_test > 0:
            result = self._run_idle_stability(core_id, result)
        if result.verdict is not False and result.outcome is not Outcome.CUT_SHORT:
            result = self._check_the_log(core_id, result)
        if result.outcome is Outcome.CUT_SHORT:
            log.info("core %d: %s", core_id, result.detail)
            self._settle(status)
            return

        status.elapsed_seconds = time.monotonic() - self._core_started
        if not result.passed:
            self._finish(status, result)
        found = None
        if self.config.idle_between_cores > 0 and not self._ends_run(result.outcome):
            found = self._watch_idle(core_id, self.config.idle_between_cores, "inter-core idle", self._thermal)
        if result.passed:
            self._finish(status, _with(result, found))
        elif found is not None and not _unread_twice(result, found):
            self._found(core_id, found)
        else:
            self._settle(status)

    def _finish(self, status: CoreTestStatus, result: StressResult) -> None:
        """End the core's round with its result."""
        status.iterations += 1
        result = replace(result, duration_seconds=status.elapsed_seconds, iterations_completed=status.iterations)
        self.results[status.core_id].append(result)
        self._count(status, result)
        for cb in self.on_core_finish:
            cb(status.core_id, result)

    def _found(self, core_id: int, found: LaneSignal) -> None:
        """Tell what showed about a core beside its rounds: it weighs like a round's result and ends none."""
        if core_id not in self.core_status:
            self.core_status[core_id] = CoreTestStatus(core_id=core_id, ccd=self.topology.cores[core_id].ccd)
        said = StressResult(core_id=core_id, outcome=found.outcome, detail=found.text, duration_seconds=0.0)
        self._count(self.core_status[core_id], said)
        for cb in self.on_core_found:
            cb(core_id, said)

    def _count(self, status: CoreTestStatus, said: StressResult) -> None:
        if not said.passed:
            status.last_error = said.detail
        if said.verdict is False:
            status.errors += 1
        verdicts = self._verdicts.setdefault(status.core_id, [])
        verdicts.append(said.verdict)
        status.so_far = STATE_OF[joint_verdict(verdicts)]
        if self._ends_run(said.outcome):
            self._stop_event.set()
        self._settle(status)

    def _charge_other_cores(self) -> None:
        """Fail each core a machine check named while another was tested, once in that core's test."""
        events = [event for event in self.observed if isinstance(event, CoreMachineCheck)]
        self.observed.clear()
        for event in events:
            named = self._core_of.get(event.cpu)
            if named == self._current_core or named in self._named_beside:
                continue
            self._named_beside.add(named)
            if named is None:
                self._note(f"machine check on CPU {event.cpu}, which no core of the topology has: {event.message}")
                continue
            text = f"machine check while core {self._current_core} was tested: {event.message}"
            self._found(named, LaneSignal(Outcome.OWN_CORE_MCE, text))

    def _load(self, supervisor: Supervisor, lane: Lane, duration: float) -> StressResult:
        result = supervisor.run([lane], self.stress_config, duration)[lane.core_id]
        self._charge_other_cores()
        return result

    def _run_variable_load(self, lane: Lane, total_duration: float) -> StressResult:
        self._set_phase(lane.core_id, "variable load")
        supervisor = self._supervisor("variable load")
        start = time.monotonic()
        deadline = start + total_duration
        interval = self.config.variable_load_interval
        load_on = True
        launched = False
        while time.monotonic() < deadline and not self._stop_event.is_set():
            segment = min(interval, deadline - time.monotonic())
            if load_on:
                if segment < interval:
                    break
                launched = True
                result = self._load(supervisor, lane, segment)
                if not result.passed:
                    return result
            else:
                idle = self._idle(lane.core_id, segment, "idle transition", self._thermal)
                if idle is not None:
                    return StressResult(
                        core_id=lane.core_id,
                        outcome=idle.outcome,
                        detail=idle.text,
                        duration_seconds=time.monotonic() - start,
                    )
            load_on = not load_on
        elapsed = time.monotonic() - start
        if self._stop_event.is_set():
            return _phase_cut(lane.core_id, "variable load", elapsed)
        if not launched:
            return StressResult(
                core_id=lane.core_id,
                outcome=Outcome.NO_WORK_DONE,
                detail=(
                    f"variable load phase of {total_duration:.1f}s is shorter than one {interval:.1f}s load "
                    "segment: no work done, verdict unavailable"
                ),
                duration_seconds=elapsed,
            )
        return StressResult(core_id=lane.core_id, outcome=Outcome.PASS, detail="", duration_seconds=elapsed)

    def _run_idle_stability(self, core_id: int, passed: StressResult) -> StressResult:
        phase = "idle stability"
        found = self._watch_idle(core_id, self.config.idle_stability_test, phase, self._thermal)
        if found is not None:
            return StressResult(core_id=core_id, outcome=found.outcome, detail=found.text, duration_seconds=0.0)
        if self._stop_event.is_set():
            return _phase_cut(core_id, phase, 0.0)
        return passed

    def _check_the_log(self, core_id: int, result: StressResult) -> StressResult:
        """The result once the kernel log was read one poll after the core's last load. Nothing loads the CPU any more,
        so no heat ends this watch, and a pass needs all of it."""
        found = self._watch_idle(core_id, kernel.mce_settle_s(), LATE_RECORDS, None)
        if result.passed and found is None and self._stop_event.is_set():
            return _phase_cut(core_id, LATE_RECORDS, 0.0)
        return _with(result, found)

    def _watch_idle(
        self, core_id: int, duration: float, phase_name: str, thermal: ThermalWatch | None
    ) -> LaneSignal | None:
        self._set_phase(core_id, phase_name)
        return self._idle(core_id, duration, phase_name, thermal)

    def _idle(self, core_id: int, duration: float, phase_name: str, thermal: ThermalWatch | None) -> LaneSignal | None:
        return execution.watch_idle(
            cpus=tuple(self.topology.cores[core_id].logical_cpus),
            duration=duration,
            thermal=thermal,
            sensors=self._sensors.read,
            detector=self.detector,
            stop_event=self._stop_event,
            observed=self.observed,
            on_read=self._charge_other_cores,
            phase=phase_name,
        )


def _unread_twice(result: StressResult, found: LaneSignal) -> bool:
    return found.outcome is result.outcome is Outcome.UNVERIFIED


def _with(result: StressResult, found: LaneSignal | None) -> StressResult:
    """The result with what a later watch of the same core found: the stronger of the two decides and both are told."""
    if found is None or _unread_twice(result, found):
        return result
    both = sorted(((result.outcome, result.detail), (found.outcome, found.text)), key=lambda told: told[0].rank)
    return replace(result, outcome=both[0][0], detail="; also: ".join(text for _, text in both if text))


def _phase_cut(core_id: int, phase: str, duration: float) -> StressResult:
    return StressResult(
        core_id=core_id,
        outcome=Outcome.CUT_SHORT,
        detail=f"{phase} phase stopped before its end: no verdict of its own",
        duration_seconds=duration,
    )

"""TestRunLogger — connects TestWorker Qt signals to HistoryDB writes.

All signal handlers run on the GUI thread (Qt signal delivery), so there
are no threading concerns.  Each handler does a single auto-commit INSERT
or UPDATE against the WAL-mode SQLite database.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from dataclasses import asdict
from typing import TYPE_CHECKING

from corecycler.engine.backends.base import VERDICT_WORDS
from corecycler.history.context import SHAPER, find_or_create_context, read_setup, setup_change, tuning_context
from corecycler.history.db import (
    ENDED_EARLY,
    SAMPLE_BLOCK_S,
    SETUP_CHANGED,
    CoreResultRecord,
    EventRecord,
    HistoryDB,
    RunRecord,
    TelemetrySample,
    core_verdicts,
)

if TYPE_CHECKING:
    from corecycler.config.settings import TestProfile
    from corecycler.engine.backends.base import StressResult
    from corecycler.engine.scheduler import CoreTestStatus
    from corecycler.engine.topology import CPUTopology
    from corecycler.monitor.hwmon import CoreRead
    from corecycler.smu.driver import RyzenSMU

log = logging.getLogger(__name__)


class TestRunLogger:
    """Records a single test run into the history database.

    Create one instance per test run in ``_start_test()``, wire it to the
    ``TestWorker`` signals, and discard it in ``_on_worker_finished()``.
    """

    __test__ = False

    def __init__(
        self,
        db: HistoryDB,
        topology: CPUTopology,
        profile: TestProfile,
        smu: RyzenSMU | None = None,
        program: str | None = None,
    ) -> None:
        self._db = db
        self._start_time = time.monotonic()
        self._unwritten: list[TelemetrySample] = []
        self._unwritten_since = self._start_time
        self._result_id_by_core: dict[int, int] = {}

        self._smu, self._cores = smu, topology.physical_cores
        self._ccds = {core_id: core.ccd for core_id, core in topology.cores.items()}
        self._run_cores = set(topology.cores if profile.cores_to_test is None else profile.cores_to_test)
        self._cycle, self._rounds, self._rounds_done = 0, profile.cycle_count, 0
        self._setup = read_setup(smu, topology.physical_cores)
        self.setup_moved = False
        ctx = tuning_context(self._setup)
        context_id = find_or_create_context(db, ctx)
        log.info(
            "Tuning context %s: BIOS=%s, CO hash=%s",
            "none" if context_id is None else context_id,
            ctx.bios_version,
            ctx.co_hash[:12] if ctx.co_hash else "none",
        )

        settings_json = json.dumps(asdict(profile), default=str)

        run = RunRecord(
            status="running",
            cpu_model=topology.model_name,
            physical_cores=topology.physical_cores,
            logical_cpus=topology.logical_cpus_count,
            ccds=topology.ccds,
            is_x3d=topology.is_x3d,
            backend=profile.backend,
            stress_mode=profile.stress_mode,
            fft_preset=profile.fft_preset,
            seconds_per_core=profile.seconds_per_core,
            cycle_count=profile.cycle_count,
            stop_on_error=profile.stop_on_error,
            variable_load=profile.variable_load,
            idle_stability_test=profile.idle_stability_test,
            max_temperature=profile.max_temperature,
            settings_json=settings_json,
            total_cores=len(self._run_cores),
            context_id=context_id,
            bios_version=ctx.bios_version,
        )
        self._run_id = db.create_run(run)
        if program is not None:
            db.insert_event(EventRecord(run_id=self._run_id, event_type="program", message=program))
        shaper = "" if self._setup.shaper is None else f"{SHAPER} {self._setup.shaper}"
        self._say_of_the_setup(("When it started", shaper), ("Not read when it started", ", ".join(self._setup.unread)))

    @property
    def run_id(self) -> int:
        return self._run_id

    def on_core_started(self, core_id: int, cycle: int) -> None:
        self._cycle = cycle
        rec = CoreResultRecord(
            run_id=self._run_id,
            core_id=core_id,
            ccd=self._ccds.get(core_id),
            cycle=cycle,
        )
        result_id = self._db.insert_core_result(rec)
        self._result_id_by_core[core_id] = result_id

        self._db.insert_event(
            EventRecord(
                run_id=self._run_id,
                event_type="core_start",
                core_id=core_id,
                message=f"Core {core_id} started (cycle {cycle + 1})",
            )
        )

    def on_core_finished(self, core_id: int, result: StressResult) -> None:
        result_id = self._result_id_by_core.pop(core_id, None)
        if result_id is None:
            return

        self._db.update_core_result(
            result_id,
            finished_at=HistoryDB._now_iso(),
            passed=result.verdict,
            error_message=None if result.passed else result.detail,
            error_type=None if result.passed else result.outcome.value,
            elapsed_seconds=result.duration_seconds,
            iterations_completed=result.iterations_completed,
            output=result.output,
        )

        self._say_of_a_core(core_id, result)

    def on_core_found(self, core_id: int, found: StressResult) -> None:
        """Record what showed about a core beside its rounds as a finished row of its own."""
        self._run_cores.add(core_id)
        self._db.insert_core_result(
            CoreResultRecord(
                run_id=self._run_id,
                core_id=core_id,
                ccd=self._ccds.get(core_id),
                cycle=self._cycle,
                finished_at=HistoryDB._now_iso(),
                passed=found.verdict,
                error_message=found.detail,
                error_type=found.outcome.value,
            )
        )
        self._say_of_a_core(core_id, found)

    def _say_of_a_core(self, core_id: int, result: StressResult) -> None:
        event_type = "core_finish" if result.passed else "error"
        msg = f"Core {core_id} {VERDICT_WORDS[result.verdict]}"
        if result.detail:
            msg += f": {result.detail}"

        self._db.insert_event(
            EventRecord(
                run_id=self._run_id,
                event_type=event_type,
                core_id=core_id,
                message=msg,
            )
        )

    def on_noted(self, text: str) -> None:
        self._db.insert_event(EventRecord(run_id=self._run_id, event_type="info", message=text))

    def on_status_updated(self, core_id: int, status: CoreTestStatus) -> None:
        result_id = self._result_id_by_core.get(core_id)
        if result_id is None:
            return
        self._db.update_core_result(
            result_id,
            elapsed_seconds=status.elapsed_seconds,
        )

    def on_cycle_completed(self, cycle: int) -> None:
        self._rounds_done = cycle + 1
        self._db.insert_event(
            EventRecord(
                run_id=self._run_id,
                event_type="cycle",
                message=f"Cycle {cycle + 1} completed",
            )
        )

    def on_test_completed(self, crash: str | None = None) -> None:
        early = self._rounds_done < self._rounds
        self._ended(ENDED_EARLY if early else "completed", crash)
        if early:
            self.on_noted(f"Ended early: {self._rounds_done} of {self._rounds} rounds completed")

    def on_test_stopped(self, crash: str | None = None) -> None:
        self._ended("stopped", crash)
        self.on_noted(f"Stopped: {self._rounds_done} of {self._rounds} rounds completed")

    def _ended(self, status: str, crash: str | None) -> None:
        self.write_telemetry()
        self._judge_setup()
        self._end(SETUP_CHANGED if self.setup_moved else status)
        if crash is not None:
            self.on_noted(f"Test worker crashed: {crash}")

    def _judge_setup(self) -> None:
        """Whether the setup the run started under is another now. A change is recorded with the run, and so is a
        fact that cannot be read any more, which is no change."""
        moved, unread = setup_change(self._setup, read_setup(self._smu, self._cores))
        self._say_of_the_setup(("Changed while it ran", moved), ("Not read when it ended", unread))
        self.setup_moved = bool(moved)

    def _say_of_the_setup(self, *said: tuple[str, str]) -> None:
        for when, facts in said:
            if facts:
                self._db.insert_event(EventRecord(run_id=self._run_id, event_type="setup", message=f"{when}: {facts}"))

    def _end(self, status: str) -> None:
        cores = Counter(core_verdicts(self._db.get_core_results(self._run_id)).values())
        self._db.finish_run(
            self._run_id,
            status=status,
            total_cores=len(self._run_cores),
            cores_passed=cores[True],
            cores_failed=cores[False],
            total_seconds=time.monotonic() - self._start_time,
        )

    def record_telemetry_sample(
        self,
        core_id: int,
        freq_mhz: float | None,
        temp_c: float | None,
        vcore_v: float | None,
        effective_max_mhz: float | None = None,
        core_read: CoreRead | None = None,
    ) -> None:
        _, clock, effective, c0, volts = core_read if core_read is not None else (None, None, None, None, None)
        now = time.monotonic()
        if not self._unwritten:
            self._unwritten_since = now
        self._unwritten.append(
            TelemetrySample(
                run_id=self._run_id,
                core_id=core_id,
                timestamp=HistoryDB._now_iso(),
                freq_mhz=freq_mhz,
                effective_max_mhz=effective_max_mhz,
                temp_c=temp_c,
                vcore_v=vcore_v,
                pm_clock_mhz=clock,
                pm_effective_mhz=effective,
                pm_c0_pct=c0,
                pm_volts=volts,
            )
        )
        if now - self._unwritten_since >= SAMPLE_BLOCK_S:
            self.write_telemetry()

    def write_telemetry(self) -> None:
        if self._unwritten:
            self._db.insert_telemetry_block(self._unwritten)
            self._unwritten = []

    def update_core_telemetry_peaks(
        self,
        core_id: int,
        *,
        peak_freq_mhz: float | None = None,
        max_temp_c: float | None = None,
        min_vcore_v: float | None = None,
        max_vcore_v: float | None = None,
    ) -> None:
        result_id = self._result_id_by_core.get(core_id)
        if result_id is None:
            return
        kwargs = {}
        if peak_freq_mhz is not None:
            kwargs["peak_freq_mhz"] = peak_freq_mhz
        if max_temp_c is not None:
            kwargs["max_temp_c"] = max_temp_c
        if min_vcore_v is not None:
            kwargs["min_vcore_v"] = min_vcore_v
        if max_vcore_v is not None:
            kwargs["max_vcore_v"] = max_vcore_v
        if kwargs:
            self._db.update_core_result(result_id, **kwargs)

    def record_phase_change(self, core_id: int, phase: str) -> None:
        self._db.insert_event(
            EventRecord(
                run_id=self._run_id,
                event_type="phase_change",
                core_id=core_id,
                message=f"Core {core_id} phase: {phase}",
            )
        )

    def record_thermal_event(self, temperature: float) -> None:
        self._db.insert_event(
            EventRecord(
                run_id=self._run_id,
                event_type="thermal",
                message=f"Thermal limit reached: {temperature:.1f}°C",
            )
        )

    def record_stall_event(self, core_id: int) -> None:
        self._db.insert_event(
            EventRecord(
                run_id=self._run_id,
                event_type="stall",
                core_id=core_id,
                message=f"Stall detected on core {core_id}",
            )
        )

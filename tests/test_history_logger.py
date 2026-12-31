"""Tests for history.logger — TestRunLogger with mock-backed HistoryDB."""

from __future__ import annotations

import errno
import json
import os
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from corecycler.config.settings import TestProfile
from corecycler.engine.backends.base import Outcome, StressResult
from corecycler.engine.scheduler import CoreTestStatus
from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.history import context
from corecycler.history import logger as logger_module
from corecycler.history.db import SAMPLE_BLOCK_S, HistoryDB
from corecycler.history.logger import TestRunLogger


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture
def topology():
    """Minimal topology for logger tests."""
    topo = CPUTopology()
    topo.model_name = "AMD Ryzen 9 9950X3D"
    topo.vendor = "AuthenticAMD"
    topo.physical_cores = 8
    topo.logical_cpus_count = 16
    topo.ccds = 2
    topo.is_x3d = True
    for i in range(8):
        topo.cores[i] = PhysicalCore(core_id=i, ccd=i // 4, ccx=None, logical_cpus=(i, i + 8))
    return topo


@pytest.fixture
def profile():
    return TestProfile(
        name="Test",
        backend="mprime",
        stress_mode="SSE",
        fft_preset="SMALL",
        seconds_per_core=600,
        cycle_count=2,
    )


@pytest.fixture
def logger(db, topology, profile):
    return TestRunLogger(db, topology, profile)


def judged(logger, core: int, *outcomes: Outcome) -> None:
    for cycle, outcome in enumerate(outcomes):
        logger.on_core_started(core, cycle)
        logger.on_core_finished(core, StressResult(core_id=core, outcome=outcome, detail="why", duration_seconds=1.0))


def ends(logger) -> None:
    for cycle in range(2):
        logger.on_cycle_completed(cycle)
    logger.on_test_completed()


class TestLoggerInit:
    def test_creates_run_record(self, db, logger):
        run = db.get_run(logger.run_id)
        assert run is not None
        assert run.status == "running"
        assert run.backend == "mprime"
        assert run.stress_mode == "SSE"

    def test_settings_snapshot(self, db, logger):
        run = db.get_run(logger.run_id)
        settings = json.loads(run.settings_json)
        assert settings["backend"] == "mprime"
        assert settings["seconds_per_core"] == 600


class TestCoreLifecycle:
    def test_core_started_creates_result_and_event(self, db, logger):
        logger.on_core_started(3, 0)

        results = db.get_core_results(logger.run_id)
        assert len(results) == 1
        assert results[0].core_id == 3
        assert results[0].cycle == 0
        assert results[0].passed is None

        events = db.get_events(logger.run_id, event_type="core_start")
        assert len(events) == 1
        assert "Core 3" in events[0].message

    def test_core_finished_updates_result(self, db, logger):
        logger.on_core_started(5, 0)

        result = StressResult(
            core_id=5,
            outcome=Outcome.PASS,
            detail="",
            duration_seconds=600.0,
            iterations_completed=1,
        )
        logger.on_core_finished(5, result)

        results = db.get_core_results(logger.run_id)
        assert len(results) == 1
        assert results[0].passed is True
        assert results[0].elapsed_seconds == 600.0
        assert results[0].error_message is None
        assert results[0].error_type is None
        assert results[0].finished_at is not None

    @pytest.mark.req("VERDICT.42")
    @pytest.mark.parametrize(
        ("note", "told"), [("", "Core 5 PASS"), ("others took 18%", "Core 5 PASS: others took 18%")]
    )
    def test_a_pass_tells_its_note_and_stores_no_error(self, db, logger, note, told):
        logger.on_core_started(5, 0)
        logger.on_core_finished(5, StressResult(core_id=5, outcome=Outcome.PASS, detail=note, duration_seconds=1.0))
        assert db.get_events(logger.run_id, event_type="core_finish")[0].message == told
        assert db.get_core_results(logger.run_id)[0].error_message is None

    def test_core_finished_with_error(self, db, logger):
        logger.on_core_started(2, 0)

        result = StressResult(
            core_id=2,
            outcome=Outcome.OWN_CORE_MCE,
            detail="MCE detected on CPU 4",
            duration_seconds=120.0,
            output="the tool's last lines",
        )
        logger.on_core_finished(2, result)

        results = db.get_core_results(logger.run_id)
        assert results[0].passed is False
        assert results[0].error_message == "MCE detected on CPU 4"
        assert results[0].error_type == "mce"
        kept = db._execute_raw("SELECT output FROM core_results WHERE id=?", (results[0].id,)).fetchone()[0]
        assert kept == "the tool's last lines"

        events = db.get_events(logger.run_id, event_type="error")
        assert len(events) == 1
        assert "MCE" in events[0].message

    @pytest.mark.req("RUN.verdict")
    def test_a_test_without_a_verdict_is_stored_as_none_with_its_reason(self, db, logger):
        logger.on_core_started(2, 0)
        hot = StressResult(core_id=2, outcome=Outcome.THERMAL, detail="96.0 C", duration_seconds=12.0)
        logger.on_core_finished(2, hot)
        row = db.get_core_results(logger.run_id)[0]
        assert (row.passed, row.error_type, row.error_message) == (None, "thermal", "96.0 C")
        assert row.finished_at is not None
        assert [e.message for e in db.get_events(logger.run_id, event_type="error")] == ["Core 2 no verdict: 96.0 C"]

    def test_core_finished_without_start_is_noop(self, db, logger):
        """If on_core_finished is called without on_core_started, no crash."""
        result = StressResult(core_id=99, outcome=Outcome.PASS, detail="", duration_seconds=1.0)
        logger.on_core_finished(99, result)
        assert db.get_core_results(logger.run_id) == []


class TestFoundOutsideACoresOwnTest:
    FOUND = StressResult(core_id=5, outcome=Outcome.OWN_CORE_MCE, detail="machine check: x", duration_seconds=0.0)

    @pytest.mark.req("RUN.found")
    def test_it_is_a_finished_row_of_its_own_in_the_round_under_test_beside_the_core_s_own(self, db, logger):
        judged(logger, 5, Outcome.PASS)
        logger.on_core_started(0, 1)
        logger.on_core_found(5, self.FOUND)
        rows = db.get_core_results(logger.run_id)
        assert [(row.core_id, row.ccd, row.cycle, row.passed, row.error_type, row.error_message) for row in rows] == [
            (5, 1, 0, True, None, None),
            (0, 0, 1, None, None, None),
            (5, 1, 1, False, "mce", "machine check: x"),
        ]
        assert [row.finished_at is not None for row in rows] == [True, False, True]
        told = db.get_events(logger.run_id, event_type="error")
        assert [(event.core_id, event.message) for event in told] == [(5, "Core 5 FAIL: machine check: x")]

    @pytest.mark.req("RUN.found")
    def test_it_leaves_the_row_of_a_core_s_own_test_open_until_that_test_ends(self, db, logger):
        logger.on_core_started(5, 0)
        logger.on_core_found(5, self.FOUND)
        logger.on_core_finished(5, StressResult(core_id=5, outcome=Outcome.PASS, detail="", duration_seconds=9.0))
        assert [(row.passed, row.elapsed_seconds) for row in db.get_core_results(logger.run_id)] == [
            (True, 9.0),
            (False, 0.0),
        ]

    @pytest.mark.req("RUN.found")
    @pytest.mark.parametrize(("chosen", "total"), [([0], 2), ([0, 5], 2), (None, 8)])
    def test_a_core_the_run_did_not_choose_counts_in_it_from_then_on(self, db, topology, profile, chosen, total):
        profile.cores_to_test = chosen
        logger = TestRunLogger(db, topology, profile)
        judged(logger, 0, Outcome.PASS)
        logger.on_core_found(5, self.FOUND)
        ends(logger)
        run = db.get_run(logger.run_id)
        assert (run.total_cores, run.cores_passed, run.cores_failed) == (total, 1, 1)

    def test_a_note_and_the_reason_of_a_crashed_run_are_events_of_the_run(self, db, logger):
        logger.on_noted("machine-check poll raised")
        logger.on_test_completed(crash="boom")
        said = [event.message for event in db.get_events(logger.run_id, event_type="info")]
        assert said == [
            "machine-check poll raised",
            "Test worker crashed: boom",
            "Ended early: 0 of 2 rounds completed",
        ]


class TestStatusAndCycle:
    def test_status_updated(self, db, logger):
        logger.on_core_started(0, 0)
        status = CoreTestStatus(core_id=0, elapsed_seconds=30.0)
        logger.on_status_updated(0, status)

        results = db.get_core_results(logger.run_id)
        assert results[0].elapsed_seconds == 30.0

    def test_cycle_completed(self, db, logger):
        logger.on_cycle_completed(0)

        events = db.get_events(logger.run_id, event_type="cycle")
        assert len(events) == 1
        assert "Cycle 1" in events[0].message


class TestTestCompletion:
    @pytest.mark.req("RUN.verdict")
    @pytest.mark.parametrize(("end", "status"), [("on_test_completed", "ended early"), ("on_test_stopped", "stopped")])
    def test_a_run_ends_with_what_its_recorded_cores_say(self, db, logger, end, status):
        judged(logger, 0, Outcome.PASS, Outcome.PASS)
        judged(logger, 1, Outcome.COMPUTATION, Outcome.PASS)
        judged(logger, 2, Outcome.PASS, Outcome.THERMAL)
        logger.on_core_started(3, 1)
        getattr(logger, end)()
        run = db.get_run(logger.run_id)
        assert (run.status, run.cores_passed, run.cores_failed, run.total_cores) == (status, 1, 1, 8)
        assert run.finished_at is not None

    @pytest.mark.req("RUN.rounds")
    @pytest.mark.parametrize("chosen", [[0, 5], None], ids=["two cores ticked", "every core"])
    def test_a_run_holds_its_own_core_count_from_its_start(self, db, topology, profile, chosen):
        profile.cores_to_test = chosen
        run = db.get_run(TestRunLogger(db, topology, profile).run_id)
        assert run.total_cores == (2 if chosen else 8)

    @pytest.mark.req("RUN.rounds")
    @pytest.mark.parametrize(
        ("done", "status", "said"),
        [(1, "ended early", ["Ended early: 1 of 2 rounds completed"]), (2, "completed", [])],
    )
    def test_a_run_that_ended_before_its_last_round_says_so(self, db, logger, done, status, said):
        for cycle in range(done):
            logger.on_cycle_completed(cycle)
        logger.on_test_completed()
        assert db.get_run(logger.run_id).status == status
        assert [event.message for event in db.get_events(logger.run_id, event_type="info")] == said

    @pytest.mark.req("RUN.setup")
    def test_a_run_that_ended_early_under_a_changed_setup_ends_as_setup_changed(self, db, logger, monkeypatch):
        monkeypatch.setattr(logger_module, "setup_change", lambda before, now: ("PPT 142 W -> 200 W", ""))
        logger.on_test_completed()
        assert db.get_run(logger.run_id).status == "setup changed"

    @pytest.mark.req("T23.window.crash")
    @pytest.mark.parametrize(("crash", "said"), [(None, []), ("boom", ["Test worker crashed: boom"])])
    def test_a_stopped_run_says_how_far_it_came_and_why_its_worker_crashed(self, db, logger, crash, said):
        logger.on_cycle_completed(0)
        logger.on_test_stopped(crash=crash)
        assert db.get_run(logger.run_id).status == "stopped"
        events = [event.message for event in db.get_events(logger.run_id, event_type="info")]
        assert events == [*said, "Stopped: 1 of 2 rounds completed"]


class TestTelemetry:
    def test_samples_wait_in_memory_until_the_run_ends(self, db, logger):
        logger.record_telemetry_sample(0, 5500.0, 75.0, 1.2)
        logger.record_telemetry_sample(0, 5600.0, 76.0, 1.21)
        assert db.get_telemetry(logger.run_id) == []
        logger.on_test_stopped()
        samples = db.get_telemetry(logger.run_id, core_id=0)
        assert [(s.freq_mhz, s.temp_c) for s in samples] == [(5500.0, 75.0), (5600.0, 76.0)]
        assert all(s.timestamp for s in samples)

    @pytest.mark.req("T34.telemetry")
    def test_a_sample_keeps_the_boost_ceiling_it_was_given(self, db, logger):
        logger.record_telemetry_sample(0, 5500.0, 75.0, 1.2, effective_max_mhz=5700.0)
        logger.on_test_stopped()
        [sample] = db.get_telemetry(logger.run_id)
        assert (sample.freq_mhz, sample.effective_max_mhz) == (5500.0, 5700.0)
        assert (sample.pm_clock_mhz, sample.pm_effective_mhz, sample.pm_c0_pct, sample.pm_volts) == (None,) * 4

    @pytest.mark.req("O19.stretch")
    def test_a_sample_keeps_the_tested_core_s_pm_table_reading(self, db, logger):
        logger.record_telemetry_sample(0, 5500.0, 75.0, 1.2, core_read=(0, 5510.0, 5400.0, 99.0, 1.18))
        logger.on_test_stopped()
        [sample] = db.get_telemetry(logger.run_id)
        assert (sample.pm_clock_mhz, sample.pm_effective_mhz, sample.pm_c0_pct, sample.pm_volts) == (
            5510.0,
            5400.0,
            99.0,
            1.18,
        )

    @pytest.mark.req("D78")
    def test_a_block_is_written_once_its_first_sample_is_a_block_period_old(self, db, logger, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(logger_module.time, "monotonic", lambda: now[0])
        logger.record_telemetry_sample(0, 5500.0, 75.0, 1.2)
        now[0] += SAMPLE_BLOCK_S - 0.5
        logger.record_telemetry_sample(0, 5600.0, 76.0, 1.21)
        assert db.get_telemetry(logger.run_id) == []
        now[0] += 0.5
        logger.record_telemetry_sample(0, 5700.0, 77.0, 1.22)
        assert len(db.get_telemetry(logger.run_id)) == 3
        logger.record_telemetry_sample(0, 5800.0, 78.0, 1.23)
        assert len(db.get_telemetry(logger.run_id)) == 3
        logger.on_test_completed()
        assert len(db.get_telemetry(logger.run_id)) == 4

    def test_update_peaks(self, db, logger):
        logger.on_core_started(0, 0)
        logger.update_core_telemetry_peaks(
            0,
            peak_freq_mhz=5800.0,
            max_temp_c=82.0,
            min_vcore_v=1.05,
            max_vcore_v=1.35,
        )

        results = db.get_core_results(logger.run_id)
        assert results[0].peak_freq_mhz == 5800.0
        assert results[0].max_temp_c == 82.0


class TestEventHelpers:
    def test_record_phase_change(self, db, logger):
        logger.record_phase_change(3, "variable load")
        events = db.get_events(logger.run_id, event_type="phase_change")
        assert len(events) == 1
        assert "variable load" in events[0].message

    def test_record_thermal_event(self, db, logger):
        logger.record_thermal_event(95.5)
        events = db.get_events(logger.run_id, event_type="thermal")
        assert len(events) == 1
        assert "95.5" in events[0].message

    def test_record_stall_event(self, db, logger):
        logger.record_stall_event(7)
        events = db.get_events(logger.run_id, event_type="stall")
        assert len(events) == 1
        assert "core 7" in events[0].message.lower()


FLAT = ((0, 0, 0),) * 5
MAX_AT_MINUS_2 = (*FLAT[:4], (0, -2, 0))


@dataclass
class SetupSmu:
    co: dict[int, int | None] = field(default_factory=lambda: {0: -10, 3: -10})
    scalar: float | None = 1.0
    boost: int | None = 5750
    shaper: tuple | None = FLAT
    limits: tuple[float | None, float | None, float | None] = (142.0, 110.0, 170.0)
    commands: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(has_co=True, get_curve_shaper_cmd=0x84))

    def get_all_co_offsets(self, _cores):
        return dict(self.co)

    def get_pbo_scalar(self):
        return self.scalar

    def get_boost_limit(self):
        return self.boost

    def get_curve_shaper(self):
        return self.shaper


@pytest.fixture
def smu(monkeypatch):
    smu = SetupSmu()
    monkeypatch.setattr(context.pmtable, "read_power_limits", lambda: smu.limits)
    return smu


MOVES = [
    ({"co": {0: -10, 3: -20}}, "core 3 CO -10 to -20"),
    ({"scalar": 10.0}, "PBO scalar 1 to 10"),
    ({"boost": 5850}, "boost limit 5750 MHz to 5850 MHz"),
    ({"limits": (200.0, 110.0, 170.0)}, "PPT 142 W to 200 W"),
    ({"limits": (142.0, 160.0, 170.0)}, "TDC 110 A to 160 A"),
    ({"limits": (142.0, 110.0, 225.0)}, "EDC 170 A to 225 A"),
    ({"shaper": MAX_AT_MINUS_2}, "Curve Shaper 0 to Max 0/-2/0"),
    (
        {"co": {0: -5, 3: -20}, "boost": 5850},
        "core 0 CO -10 to -5; core 3 CO -10 to -20; boost limit 5750 MHz to 5850 MHz",
    ),
]
MOVED_IDS = ["a core", "scalar", "boost", "PPT", "TDC", "EDC", "Shaper", "several"]


AT_0 = "When it started: Curve Shaper 0"


def setup_events(db, logger):
    return [event.message for event in db.get_events(logger.run_id) if event.event_type == "setup"]


def test_a_run_stores_how_long_it_lasted(db, logger):
    logger._start_time -= 65
    logger.on_test_completed()
    assert 65 <= db.get_run(logger.run_id).total_seconds < 125


@pytest.mark.req("RUN.found")
def test_what_shows_about_a_core_before_the_first_one_starts_is_stored_in_the_first_round(db, logger):
    logger.on_core_found(3, StressResult(core_id=3, outcome=Outcome.OWN_CORE_MCE, detail="mce", duration_seconds=0.0))
    assert [(row.core_id, row.cycle, row.passed) for row in db.get_core_results(logger.run_id)] == [(3, 0, False)]


@pytest.mark.req("RUN.setup")
def test_a_run_whose_end_the_database_refuses_claims_no_change_of_its_setup(logger, monkeypatch):
    monkeypatch.setattr(logger, "write_telemetry", MagicMock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        logger.on_test_completed()
    assert logger.setup_moved is False


@pytest.mark.req("RUN.program")
def test_a_run_names_the_program_it_starts_in_its_first_event(db, topology, profile):
    named = TestRunLogger(db, topology, profile, program="08-NHM ~ Ushio 1a2b")
    unread = ("setup", "Not read when it started: CO")
    assert [(e.event_type, e.message) for e in db.get_events(named.run_id)] == [
        ("program", "08-NHM ~ Ushio 1a2b"),
        unread,
    ]
    unnamed = TestRunLogger(db, topology, profile)
    assert [(e.event_type, e.message) for e in db.get_events(unnamed.run_id)] == [unread]


@pytest.mark.req("RUN.setup")
class TestSetupOfARun:
    @pytest.mark.parametrize(("moved", "said"), MOVES, ids=MOVED_IDS)
    def test_a_run_whose_setup_changed_while_it_ran_says_so_and_ends_as_that(
        self, db, topology, profile, smu, moved, said
    ):
        logger = TestRunLogger(db, topology, profile, smu=smu)
        for name, value in moved.items():
            setattr(smu, name, value)
        judged(logger, 3, Outcome.PASS)
        logger.on_test_completed()
        run = db.get_run(logger.run_id)
        assert (run.status, run.cores_passed) == ("setup changed", 1)
        assert logger.setup_moved
        assert setup_events(db, logger) == [AT_0, f"Changed while it ran: {said}"]

    def test_a_run_whose_setup_held_completes_and_says_nothing_of_it(self, db, topology, profile, smu):
        logger = TestRunLogger(db, topology, profile, smu=smu)
        ends(logger)
        assert (db.get_run(logger.run_id).status, setup_events(db, logger)) == ("completed", [AT_0])
        assert not logger.setup_moved

    def test_a_fact_that_cannot_be_read_at_the_end_is_named_and_is_no_change(self, db, topology, profile, smu):
        logger = TestRunLogger(db, topology, profile, smu=smu)
        smu.co[3], smu.limits, smu.shaper = None, (None, 110.0, 170.0), None
        ends(logger)
        assert db.get_run(logger.run_id).status == "completed"
        assert setup_events(db, logger) == [AT_0, "Not read when it ended: core 3 CO, PPT, Curve Shaper"]

    def test_a_fact_read_only_at_the_end_is_named_as_unread_at_the_start_and_is_no_change(
        self, db, topology, profile, smu
    ):
        smu.co[3], smu.boost, smu.shaper = None, None, None
        logger = TestRunLogger(db, topology, profile, smu=smu)
        smu.co[3], smu.boost, smu.shaper = -20, 5850, MAX_AT_MINUS_2
        ends(logger)
        assert db.get_run(logger.run_id).status == "completed"
        assert setup_events(db, logger) == ["Not read when it started: core 3 CO, Curve Shaper"]

    def test_a_stopped_run_whose_setup_changed_ends_as_that_too(self, db, topology, profile, smu):
        logger = TestRunLogger(db, topology, profile, smu=smu)
        smu.co[3] = -20
        logger.on_test_stopped()
        assert db.get_run(logger.run_id).status == "setup changed"
        assert setup_events(db, logger) == [AT_0, "Changed while it ran: core 3 CO -10 to -20"]

    @pytest.mark.parametrize("moved", [move for move, _ in MOVES], ids=MOVED_IDS)
    def test_runs_whose_setups_differ_in_any_fact_share_no_setup(self, db, topology, profile, smu, moved):
        first = TestRunLogger(db, topology, profile, smu=smu)
        again = TestRunLogger(db, topology, profile, smu=smu)
        for name, value in moved.items():
            setattr(smu, name, value)
        other = TestRunLogger(db, topology, profile, smu=smu)
        setups = [db.get_run(logger.run_id).context_id for logger in (first, again, other)]
        assert setups[0] == setups[1] != setups[2]
        kept = db.get_context(setups[2])
        assert (kept.pbo_scalar, kept.boost_limit_mhz) == (smu.scalar, smu.boost)
        assert (kept.ppt_limit_w, kept.tdc_limit_a, kept.edc_limit_a) == smu.limits

    def test_a_setup_names_its_curve_shaper_in_its_note_and_each_run_names_the_one_it_started_with(
        self, db, topology, profile, smu
    ):
        smu.shaper = MAX_AT_MINUS_2
        logger = TestRunLogger(db, topology, profile, smu=smu)
        setup = db.get_context(db.get_run(logger.run_id).context_id)
        assert setup.notes == "Curve Shaper Max 0/-2/0"
        db.update_context_notes(setup.id, "new cooler")
        assert setup_events(db, logger) == ["When it started: Curve Shaper Max 0/-2/0"]

    def test_a_curve_shaper_that_cannot_be_read_makes_a_setup_of_its_own_that_says_so(
        self, db, topology, profile, smu, caplog
    ):
        with caplog.at_level("WARNING", logger=context.__name__):
            at_0 = db.get_run(TestRunLogger(db, topology, profile, smu=smu).run_id)
            assert caplog.records == []
            smu.shaper = None
            logger = TestRunLogger(db, topology, profile, smu=smu)
        unread = db.get_run(logger.run_id)
        assert unread.context_id != at_0.context_id
        assert [db.get_context(run.context_id).notes for run in (at_0, unread)] == ["", "Curve Shaper not read"]
        assert setup_events(db, logger) == ["Not read when it started: Curve Shaper"]
        assert "Tuning context: the Curve Shaper could not be read, so this is a setup of its own" in caplog.text

    @pytest.mark.req("T22.history.co")
    def test_a_run_without_the_smu_driver_says_the_co_was_not_read(self, db, topology, profile):
        logger = TestRunLogger(db, topology, profile)
        ends(logger)
        assert setup_events(db, logger) == ["Not read when it started: CO"]
        assert db.get_context(db.get_run(logger.run_id).context_id).co_offsets_json == "{}"

    def test_a_cpu_without_a_curve_shaper_says_nothing_of_one(self, db, topology, profile, smu, caplog):
        smu.shaper, smu.commands.get_curve_shaper_cmd = None, None
        with caplog.at_level("WARNING", logger=context.__name__):
            logger = TestRunLogger(db, topology, profile, smu=smu)
        assert (caplog.text, setup_events(db, logger)) == ("", [])
        assert db.get_context(db.get_run(logger.run_id).context_id).notes == ""

    def test_a_cpu_without_curve_optimizer_misses_no_core_s_value(self, db, topology, profile, smu):
        smu.co, smu.commands.has_co = {0: None, 3: None}, False
        assert setup_events(db, TestRunLogger(db, topology, profile, smu=smu)) == [AT_0]


class TestTuningContext:
    def test_logger_without_smu_creates_context(self, db, topology, profile):
        """Logger without SMU still creates a run with a tuning context."""
        logger = TestRunLogger(db, topology, profile, smu=None)
        run = db.get_run(logger.run_id)
        assert run.context_id is not None

        ctx = db.get_context(run.context_id)
        assert ctx is not None
        assert ctx.co_offsets_json == "{}"
        assert ctx.co_hash == ""

    @pytest.mark.req("T22.F19")
    def test_a_run_whose_bios_version_cannot_be_read_joins_no_context(
        self, db, topology, profile, tmp_path, monkeypatch, caplog
    ):
        bios = tmp_path / "bios_version"
        bios.mkdir()
        read = context.read_bios_version
        monkeypatch.setattr(context, "read_bios_version", lambda _path: read(bios))
        with caplog.at_level("INFO", logger=logger_module.__name__):
            run = db.get_run(TestRunLogger(db, topology, profile, smu=None).run_id)
        unreadable = f"unreadable: {os.strerror(errno.EISDIR)}"
        assert (run.context_id, run.bios_version) == (None, unreadable)
        assert db.list_contexts() == []
        assert f"Tuning context none: BIOS={unreadable}," in caplog.text

    def test_two_runs_same_context(self, db, topology, profile):
        """Two runs without SMU share the same tuning context."""
        logger1 = TestRunLogger(db, topology, profile, smu=None)
        logger2 = TestRunLogger(db, topology, profile, smu=None)

        run1 = db.get_run(logger1.run_id)
        run2 = db.get_run(logger2.run_id)
        assert run1.context_id == run2.context_id

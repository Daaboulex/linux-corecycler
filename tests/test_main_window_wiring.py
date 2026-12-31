"""MainWindow construction and control flow against a hermetic environment.

test_main_window.py drives the slots bound to a SimpleNamespace. This file
builds the REAL window, with every door to the user's machine replaced: the
history database is in-memory, settings are never written, topology, MSR and
hwmon are stand-ins, and the worker thread is never started.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys as _sys
import threading
import time
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.config.settings import AppSettings, TestProfile, save_profile
from corecycler.engine import detector as kernel
from corecycler.engine import execution
from corecycler.engine import scheduler as scheduler_mod
from corecycler.engine.backends.base import Outcome, StressConfig, StressMode, StressResult
from corecycler.engine.detector import CoreMachineCheck
from corecycler.engine.scheduler import CoreTestStatus
from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.gui import main_window as mw
from corecycler.gui import tuner_tab
from corecycler.gui.style import SHEET, theme, tuner_phase_label
from corecycler.history.db import HistoryDB, RunRecord
from corecycler.tuner.live import Identity, Store
from corecycler.tuner.machine.types import Phase
from tests._heavy_lock import GPU_LINE, held_by_another_tool, holder_seen_by_another_tool, said_by
from tests._machine import this_boot
from tests._old_rows import seed_old_session
from tests._sensors import FakeClocks, FakeSensors, FakeTicker, a_tick
from tests._tuner_world import save_machine_session
from tests.test_smu_core_map import pr23_5600x


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _topo(cores: int = 2) -> CPUTopology:
    topo = CPUTopology(
        model_name="Test 8C X3D",
        family=26,
        model=0x44,
        physical_cores=cores,
        logical_cpus_count=cores * 2,
        smt_enabled=True,
        ccds=2,
        is_x3d=True,
        vcache_ccd=0,
    )
    for cid in range(cores):
        cpus = (cid, cid + max(8, cores))
        topo.cores[cid] = PhysicalCore(core_id=cid, ccd=cid * topo.ccds // cores, ccx=None, logical_cpus=cpus)
    return topo


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture(autouse=True)
def no_modal(monkeypatch):
    monkeypatch.setattr(mw, "QMessageBox", MagicMock())
    return mw.QMessageBox


def _settings(tmp_path, **over):
    s = AppSettings(work_dir=str(tmp_path / "work"))
    for key, value in over.items():
        setattr(s, key, value)
    return s


def _build(
    monkeypatch,
    tmp_path,
    *,
    db=None,
    db_factory=None,
    settings=None,
    settings_problem=None,
    topology=None,
    bios=None,
    adopt=None,
):
    _qapp()
    monkeypatch.setattr(mw, "load_all", MagicMock())
    monkeypatch.setattr(mw, "read_settings", lambda: (settings or _settings(tmp_path), settings_problem))
    monkeypatch.setattr(mw, "save_settings", MagicMock())
    monkeypatch.setattr(mw, "HistoryDB", db_factory or (lambda: db))
    monkeypatch.setattr(mw, "adopt_legacy_root_db", adopt or (lambda _d: None))
    monkeypatch.setattr(mw, "detect_topology", lambda: topology or _topo())
    monkeypatch.setattr(mw, "detect_bios_change", bios if callable(bios) else (lambda _d: bios))
    monkeypatch.setattr(mw, "Ticker", FakeTicker)
    monkeypatch.setattr(mw, "Sensors", FakeSensors)
    monkeypatch.setattr(mw, "Clocks", lambda: FakeClocks({0: 4400.0, 8: 4500.0, 1: 4400.0}))
    monkeypatch.setattr(mw, "lane_problem", lambda: None)
    return mw.MainWindow()


@pytest.fixture
def window(monkeypatch, tmp_path, db):
    win = _build(monkeypatch, tmp_path, db=db)
    yield win
    win._history_db = None


def _pr23_window(monkeypatch, tmp_path, db):
    from corecycler.gui import smu_tab

    class Pr23Driver:
        is_available = staticmethod(lambda: True)

        def __new__(cls, commands, writes=False):
            return pr23_5600x(commands)

    monkeypatch.setattr(smu_tab, "RyzenSMU", Pr23Driver)
    vermeer = CPUTopology(
        model_name="AMD Ryzen 5 5600X 6-Core Processor",
        family=25,
        model=0x21,
        physical_cores=6,
        logical_cpus_count=12,
        ccds=1,
    )
    for cid in range(6):
        vermeer.cores[cid] = PhysicalCore(core_id=cid, ccd=0, ccx=None, logical_cpus=(cid, cid + 6))
    return _build(monkeypatch, tmp_path, db=db, topology=vermeer)


def _mock_worker(running: bool = True):
    worker = MagicMock()
    worker.isRunning.return_value = running
    worker.wait.return_value = False
    return worker


class TestWorkerBridge:
    def test_every_scheduler_callback_reaches_a_signal(self):
        _qapp()
        scheduler = MagicMock()
        worker = mw.TestWorker(scheduler, io.BytesIO())
        seen = {}
        worker.core_started.connect(lambda c, cyc: seen.setdefault("start", (c, cyc)))
        worker.core_finished.connect(lambda c, r: seen.setdefault("finish", c))
        worker.status_updated.connect(lambda c, s: seen.setdefault("status", c))
        worker.cycle_completed.connect(lambda cyc: seen.setdefault("cycle", cyc))
        worker.test_completed.connect(lambda payload: seen.setdefault("done", payload))
        worker.core_found.connect(lambda core, found: seen.setdefault("found", (core, found.detail)))
        worker.noted.connect(lambda note: seen.setdefault("note", note))

        result = StressResult(core_id=0, outcome=Outcome.PASS, detail="", duration_seconds=1.0)
        scheduler.on_core_start[0](0, 1)
        scheduler.on_core_finish[0](0, result)
        scheduler.on_status_update[0](0, CoreTestStatus(core_id=0))
        scheduler.on_cycle_complete[0](2)
        scheduler.on_test_complete[0]({0: "passed", 3: "unjudged"})
        scheduler.on_core_found[0](3, replace(result, core_id=3, detail="machine check"))
        scheduler.on_note[0]("machine-check poll raised")

        assert seen["start"] == (0, 1)
        assert seen["finish"] == 0
        assert seen["status"] == 0
        assert seen["cycle"] == 2
        assert json.loads(seen["done"]) == {"0": "passed", "3": "unjudged"}
        assert (seen["found"], seen["note"]) == ((3, "machine check"), "machine-check poll raised")

    def test_run_delegates_to_the_scheduler(self):
        _qapp()
        scheduler = MagicMock()
        worker = mw.TestWorker(scheduler, io.BytesIO())
        worker.run()
        assert scheduler.run.called


class TestConstruction:
    def test_the_window_wires_every_tab(self, window):
        assert window._tabs.count() == 7
        assert window._history_db is not None
        assert window._topology.model_name == "Test 8C X3D"
        assert window._start_btn.isEnabled()
        assert not window._stop_btn.isEnabled()

    @pytest.mark.req("D80")
    def test_the_auto_tuner_tab_is_the_machine_s_tuner_tab(self, window):
        from corecycler.gui.tuner_tab import TunerTab

        titles = [window._tabs.tabText(i) for i in range(window._tabs.count())]
        assert titles.count("Auto-Tuner") == 1
        assert isinstance(window._tabs.widget(titles.index("Auto-Tuner")), TunerTab)

    def test_a_bios_change_reaches_the_history_tab_and_the_log(self, monkeypatch, tmp_path, db, caplog):
        from corecycler.history.context import TuningContextRecord, detect_bios_change

        db.create_run(RunRecord(started_at="2026-07-20T10:00:00+00:00", status="running"))
        db.create_context(TuningContextRecord(bios_version="2401"))
        bios = tmp_path / "bios_version"
        bios.write_text("2402\n")
        with caplog.at_level("INFO", logger=mw.__name__):
            win = _build(
                monkeypatch,
                tmp_path,
                db=db,
                bios=lambda d: detect_bios_change(d, bios_path=bios),
                adopt=lambda _d: {"runs": 2},
            )
        warning = "BIOS changed: 2401 -> 2402"
        assert win._history_tab._bios_warning == warning
        assert not win._history_tab._bios_label.isHidden()
        assert warning in caplog.text
        win._history_db = None

    def test_adoption_and_bios_failures_do_not_stop_startup_and_are_logged(self, monkeypatch, tmp_path, db, caplog):
        def _boom(_d):
            raise OSError("unreadable")

        with caplog.at_level("ERROR", logger="corecycler.gui.main_window"):
            win = _build(monkeypatch, tmp_path, db=db, bios=_boom, adopt=_boom)
        assert win._history_db is db
        assert win._history_tab._bios_label.isHidden()
        assert "Failed to detect a BIOS change" in caplog.text
        win._history_db = None

    def test_the_old_sessions_are_archived_at_start_and_a_failure_is_logged(self, monkeypatch, tmp_path, caplog):
        on_disk = HistoryDB(tmp_path / "history.db")
        seed_old_session(on_disk)
        with caplog.at_level("INFO", logger="corecycler.gui.main_window"):
            win = _build(monkeypatch, tmp_path, db=on_disk)
        assert (tmp_path / "history.db.old-tuner-sessions.json").exists()
        assert "Old tuner sessions archived to" in caplog.text
        win._history_db = None

        def _boom(_d):
            raise OSError("read-only")

        monkeypatch.setattr(mw, "archive_old_sessions", _boom)
        with caplog.at_level("ERROR", logger="corecycler.gui.main_window"):
            again = _build(monkeypatch, tmp_path, db=on_disk)
        assert "Archiving the old tuner sessions failed; their rows stay in the database" in caplog.text
        assert again._history_db is on_disk
        again._history_db = None
        on_disk.close()

    @pytest.mark.req("HEAVY.holder")
    @pytest.mark.parametrize(
        ("holder", "status"),
        [("corecycler-gui 4242 2026-10-22T14:25:03+02:00", "running"), (GPU_LINE, "crashed"), (None, "crashed")],
        ids=["another window tests", "another tool runs", "nothing runs"],
    )
    def test_a_run_still_marked_running_is_called_crashed_unless_another_window_is_testing(
        self, monkeypatch, tmp_path, db, heavy_lock, holder, status
    ):
        run = db.create_run(RunRecord(started_at=datetime.now(UTC).isoformat(), status="running"))
        with nullcontext() if holder is None else held_by_another_tool(heavy_lock, f"{holder}\n".encode()):
            window = _build(monkeypatch, tmp_path, db=db)
        assert db.get_run(run).status == status
        window._history_db = None

    @pytest.mark.req("UI5.settings_unread")
    @pytest.mark.parametrize(
        ("days", "problem", "kept"),
        [
            (90, None, ["now"]),
            (1, None, ["now"]),
            (0, None, ["old", "now"]),
            (10**6, None, ["old", "now"]),
            (90, "x", ["old", "now"]),
        ],
        ids=["longer ago than asked", "a day", "kept for ever", "longer than the calendar", "settings not read"],
    )
    def test_old_runs_are_deleted_at_start_only_as_settings_that_were_read_ask(
        self, monkeypatch, tmp_path, db, days, problem, kept
    ):
        db.create_run(RunRecord(cpu_model="old", started_at="2020-01-01T00:00:00+00:00", status="completed"))
        db.create_run(RunRecord(cpu_model="now", started_at=datetime.now(UTC).isoformat(), status="completed"))
        settings = _settings(tmp_path, history_retention_days=days)
        window = _build(monkeypatch, tmp_path, db=db, settings=settings, settings_problem=problem)
        assert window._history_db is db
        assert sorted((run.cpu_model for run in db.list_runs()), reverse=True) == kept
        window._history_db = None

    @pytest.mark.req("UI5.settings_unread")
    def test_settings_that_could_not_be_read_are_named_at_start_and_never_written_over(self, monkeypatch, tmp_path, db):
        from PySide6.QtWidgets import QLabel

        said = "settings.json: Expecting value"
        window = _build(monkeypatch, tmp_path, db=db, settings_problem=said)
        shown = {label.text(): label.toolTip() for label in window._status_bar.findChildren(QLabel)}
        assert shown["  Settings not read, defaults in use"] == (
            f"{said}\nNothing is saved over the file and no old run is deleted until it can be read."
        )
        window.close()
        assert mw.save_settings.call_args_list == []

    def test_settings_that_were_read_are_saved_with_the_window_s_size_and_nothing_is_said(
        self, monkeypatch, tmp_path, db
    ):
        from PySide6.QtWidgets import QLabel

        window = _build(monkeypatch, tmp_path, db=db)
        assert not any("Settings" in label.text() for label in window._status_bar.findChildren(QLabel))
        window.resize(1111, 777)
        window.close()
        ((saved,), _) = mw.save_settings.call_args
        assert (saved.window_width, saved.window_height) == (1111, 777)

    def test_an_unusable_database_leaves_the_window_running(self, monkeypatch, tmp_path):
        def _boom():
            raise OSError("locked")

        win = _build(monkeypatch, tmp_path, db_factory=_boom)
        assert win._history_db is None
        assert win._tabs.count() == 7

    def test_a_database_from_a_newer_build_is_refused_on_screen(self, monkeypatch, tmp_path):
        from PySide6.QtWidgets import QLabel

        path = tmp_path / "history.db"
        HistoryDB(path).close()
        newer = HistoryDB.SCHEMA_VERSION + 1
        raw = sqlite3.connect(path)
        raw.execute("UPDATE schema_version SET version=?", (newer,))
        raw.commit()
        raw.close()

        win = _build(monkeypatch, tmp_path, db_factory=lambda: HistoryDB(path))

        shown = [label.text() for label in win._status_bar.findChildren(QLabel)]
        assert win._history_db is None
        assert any(f"version {newer}" in text for text in shown)

    def test_history_recording_can_be_switched_off(self, monkeypatch, tmp_path, db):
        win = _build(monkeypatch, tmp_path, db=db, settings=_settings(tmp_path, record_history=False))
        assert win._history_db is None

    @pytest.mark.req("T23.window.probes")
    def test_the_device_line_says_what_each_probe_read(self, monkeypatch, tmp_path, db):
        from PySide6.QtWidgets import QLabel

        monkeypatch.setattr(mw, "msr_problem", lambda: "/dev/cpu/0/msr: Permission denied")
        monkeypatch.setattr(mw, "smu_problem", lambda: None)
        win = _build(monkeypatch, tmp_path, db=db)
        shown = {label.text(): label.toolTip() for label in win._status_bar.findChildren(QLabel)}
        assert shown["  At start: MSR could not be opened"] == "MSR /dev/cpu/0/msr: Permission denied"
        assert not any("ryzen_smu" in text for text in shown)
        win._history_db = None

    @pytest.mark.req("UI5.start_line")
    def test_the_device_line_names_every_device_not_opened_and_keeps_each_cause_in_its_tooltip(
        self, monkeypatch, tmp_path, db
    ):
        from PySide6.QtWidgets import QLabel

        monkeypatch.setattr(mw, "msr_problem", lambda: "/dev/cpu/0/msr: Permission denied")
        monkeypatch.setattr(mw, "smu_problem", lambda: "/sys/kernel/ryzen_smu_drv/smu_args: No such file or directory")
        win = _build(monkeypatch, tmp_path, db=db)
        shown = {label.text(): label for label in win._status_bar.findChildren(QLabel)}
        line = shown["  At start: MSR and ryzen_smu driver could not be opened"]
        assert line.toolTip() == (
            "MSR /dev/cpu/0/msr: Permission denied\n"
            "ryzen_smu driver /sys/kernel/ryzen_smu_drv/smu_args: No such file or directory"
        )
        assert line.minimumWidth() == mw.NARROWEST_STATUS
        assert line.styleSheet() == f"color: {theme.COLOR_WARN_SOFT};"
        win._history_db = None

    def test_no_device_line_when_both_probes_read_cleanly(self, monkeypatch, tmp_path, db):
        from PySide6.QtWidgets import QLabel

        monkeypatch.setattr(mw, "msr_problem", lambda: None)
        monkeypatch.setattr(mw, "smu_problem", lambda: None)
        win = _build(monkeypatch, tmp_path, db=db)
        shown = [label.text() for label in win._status_bar.findChildren(QLabel)]
        assert shown == ["Ready"]
        win._history_db = None


class TestStartTest:
    def _ready(self, window, monkeypatch, *, available=True):
        backend = MagicMock()
        backend.is_available.return_value = available
        backend.program_text.return_value = "08-NHM ~ Ushio 1a2b"
        monkeypatch.setattr(mw, "get_backend", lambda _n: backend)
        monkeypatch.setattr(mw, "TestWorker", MagicMock())
        return backend

    def test_refuses_without_topology(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)
        window._topology = None
        window._start_test()
        assert window._worker is None
        assert no_modal.warning.called

    def test_refuses_while_memory_stress_runs(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)
        window._memory_tab._stress_worker = _mock_worker()
        window._start_test()
        assert window._worker is None
        assert no_modal.warning.call_args.args[1] == "Memory Stress Active"

    def test_a_host_whose_lanes_cannot_count_oom_kills_is_refused(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)
        problem = "the lane cgroup /user.slice/app.slice does not give its scopes the memory controller"
        monkeypatch.setattr(mw, "lane_problem", lambda: problem)
        window._start_test()
        assert window._worker is None
        assert no_modal.warning.call_args.args[2] == f"Cannot start: {problem}"

    @pytest.mark.req("T23.results.summary")
    def test_a_started_run_counts_from_round_0_of_its_own_rounds(self, window, monkeypatch):
        self._ready(window, monkeypatch)
        window._config_tab._cycles_spin.setValue(3)
        window._start_test()
        update = MagicMock()
        monkeypatch.setattr(window._results_tab, "update_summary", update)
        window._update_elapsed()
        assert (update.call_args.kwargs["cycle"], update.call_args.kwargs["total_cycles"]) == (0, 3)
        window._on_test_completed(json.dumps({"0": "pending"}))
        assert (update.call_args.kwargs["cycle"], update.call_args.kwargs["total_cycles"]) == (0, 3)
        window._worker = None

    def test_no_ticked_core_is_refused(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)
        for box in window._config_tab._core_boxes.values():
            box.setChecked(False)
        window._start_test()
        assert window._worker is None
        assert no_modal.warning.call_args.args[1] == "No cores"

    def test_an_active_tuner_session_can_be_declined(self, window, monkeypatch, no_modal, tmp_path):
        self._ready(window, monkeypatch)
        saved = save_machine_session(window._history_db, tmp_path, "paused")
        window._tuner_tab.refresh()
        no_modal.question.return_value = no_modal.StandardButton.No
        window._start_test()
        assert window._worker is None
        assert f"Tuning session {saved.session_id} is paused" in no_modal.question.call_args.args[2]

    def test_an_unknown_backend_is_refused(self, window, monkeypatch, no_modal):
        def _missing(_n):
            raise KeyError("nope")

        monkeypatch.setattr(mw, "get_backend", _missing)
        monkeypatch.setattr(mw, "TestWorker", MagicMock())
        window._start_test()
        assert window._worker is None
        assert "Unknown backend" in no_modal.warning.call_args.args[2]

    def test_an_uninstalled_backend_is_refused(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch, available=False)
        asked = []
        monkeypatch.setattr(mw, "ensure_tool", lambda parent, key: asked.append(key) or False)
        window._start_test()
        assert window._worker is None
        assert len(asked) == 1, "the user must be offered a path before the test is refused"

    def test_an_uninstalled_backend_starts_once_the_user_supplies_a_path(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch, available=False)
        monkeypatch.setattr(mw, "ensure_tool", lambda parent, key: True)
        window._start_test()
        assert window._worker is not None

    def test_a_scheduler_that_cannot_start_is_reported(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)

        def _boom(**_kwargs):
            raise RuntimeError("no work dir")

        monkeypatch.setattr(mw, "CoreScheduler", _boom)
        window._start_test()
        assert window._worker is None
        assert "Failed to initialize scheduler" in no_modal.warning.call_args.args[2]

    def test_an_uncreatable_work_dir_is_reported_not_crashed(self, window, monkeypatch, no_modal):
        self._ready(window, monkeypatch)

        def _denied(_configured):
            raise PermissionError("read-only work root")

        monkeypatch.setattr(mw, "ensure_work_dir", _denied)
        window._start_test()
        assert window._worker is None
        assert "Work directory unavailable" in no_modal.warning.call_args.args[1]
        assert "read-only work root" in no_modal.warning.call_args.args[2]

    @pytest.mark.req("YC.ceiling")
    def test_a_start_hands_the_program_the_instruction_set_and_the_tests_of_the_form(self, window, monkeypatch):
        self._ready(window, monkeypatch)
        given = []
        monkeypatch.setattr(mw, "StressConfig", lambda **fields: given.append(fields) or StressConfig(**fields))
        form = window._config_tab
        form._backend_combo.setCurrentText("y-cruncher")
        form._stress_mode_combo.setCurrentIndex(form._stress_mode_combo.findData("AVX2"))
        form._tests_combo.setCurrentIndex(2)
        window._start_test()
        window._elapsed_timer.stop()
        assert [(fields["mode"], fields["tests"]) for fields in given] == [(StressMode.AVX2, ("BKT",))]

    @pytest.mark.req("YC.ceiling")
    @pytest.mark.parametrize("refusal", [OSError, RuntimeError])
    def test_a_start_the_program_cannot_run_is_refused_with_its_reason(self, window, monkeypatch, no_modal, refusal):
        backend = self._ready(window, monkeypatch)
        backend.will_run.side_effect = refusal("no y-cruncher binary for this CPU (AuthenticAMD) within SSE in /b")
        window._start_test()
        assert window._worker is None
        assert no_modal.warning.call_args.args[1:] == (
            "Cannot start",
            "no y-cruncher binary for this CPU (AuthenticAMD) within SSE in /b",
        )

    def test_a_started_test_locks_the_ui_and_logs_history(self, window, monkeypatch):
        self._ready(window, monkeypatch)
        window._start_test()
        assert window._worker is not None
        assert window._worker.start.called
        assert not window._start_btn.isEnabled()
        assert window._stop_btn.isEnabled()
        assert window._logger is not None
        assert window._elapsed_timer.isActive()
        window._elapsed_timer.stop()

    @pytest.mark.req("RUN.live")
    def test_a_start_leaves_nothing_of_an_earlier_run_or_the_tuner_in_the_core_grid(self, window, monkeypatch):
        window._core_grid.update_core_status(0, CoreTestStatus(core_id=0, state="passed", elapsed_seconds=60.0))
        window._on_tuner_core_info(1, -30, "confirm")
        self._ready(window, monkeypatch)
        window._start_test()
        assert [cell._status_label.text() for cell in window._core_grid._cells.values()] == ["Pending", "Pending"]
        window._elapsed_timer.stop()

    def test_the_history_and_the_telemetry_of_a_test_read_the_smu_through_the_tab_s_reader(
        self, monkeypatch, tmp_path, db
    ):
        win = _pr23_window(monkeypatch, tmp_path, db)
        self._ready(win, monkeypatch).program_text.side_effect = lambda config: f"the program for {config.mode.name}"
        logged, mapped, programs = [], [], []

        def logger(*_args, smu, program):
            logged.append(smu)
            programs.append(program)
            return MagicMock()

        monkeypatch.setattr(mw, "TestRunLogger", logger)
        form = win._config_tab
        form._stress_mode_combo.setCurrentIndex(form._stress_mode_combo.findData("AVX2"))
        ccds = mw.physical_ccds
        monkeypatch.setattr(mw, "physical_ccds", lambda smu, topology: mapped.append(smu) or ccds(smu, topology))
        win._start_test()
        win._active_test_core = 2
        win._sensors.give(tctl=70.0, tccd=((1, 66.0),))
        win._feed_core_grid_telemetry(win._ticker.read([]))
        reader = win._smu_tab.smu_reader
        assert (logged, mapped, programs) == ([reader], [reader], ["the program for AVX2"])
        assert reader is not win._smu_tab.smu
        win._elapsed_timer.stop()
        win._history_db = None

    @pytest.mark.req("RUN.unrecorded")
    @pytest.mark.parametrize(("stopped", "ends"), [(False, "Test complete"), (True, "Test stopped")])
    def test_a_run_the_history_cannot_take_runs_on_and_says_so_from_start_to_end(
        self, window, monkeypatch, stopped, ends
    ):
        self._ready(window, monkeypatch)

        def _boom(*_args, **_kwargs):
            raise OSError("db gone")

        kept = mw.TestRunLogger
        monkeypatch.setattr(mw, "TestRunLogger", _boom)
        window._start_test()
        assert window._worker is not None
        assert window._logger is None
        assert window._status_msg.text() == "Testing, not recorded in History: db gone"
        if stopped:
            window._stop_test()
        window._on_cycle_cached(0)
        window._on_worker_finished()
        assert window._status_msg.text() == f"{ends}, not recorded in History: db gone"
        _, lock_of_the_first = mw.TestWorker.call_args.args
        lock_of_the_first.close()
        monkeypatch.setattr(mw, "TestRunLogger", kept)
        window._start_test()
        assert window._status_msg.text() == "Testing..."
        window._on_cycle_cached(0)
        window._on_worker_finished()
        assert window._status_msg.text() == "Test complete"

    @pytest.mark.req("HEAVY.gui")
    def test_start_refuses_while_another_tool_holds_the_shared_lock_naming_it(
        self, window, monkeypatch, no_modal, heavy_lock
    ):
        self._ready(window, monkeypatch)
        with held_by_another_tool(heavy_lock, f"{GPU_LINE}\n".encode()):
            window._start_test()
        assert window._worker is None
        assert no_modal.warning.call_args.args[1:] == (
            "Cannot Start",
            f"Cannot start: another heavy test holds the shared lock: {GPU_LINE}",
        )
        assert window._start_btn.isEnabled() and not window._stop_btn.isEnabled()

    @pytest.mark.req("HEAVY.gui")
    @pytest.mark.parametrize("ends", ["finishes", "crashes"])
    def test_a_started_test_holds_the_shared_lock_for_its_run_and_lets_go_when_the_run_ends(
        self, window, monkeypatch, heavy_lock, ends
    ):
        seen = []
        scheduler = MagicMock(core_status={})

        def run():
            seen.append(holder_seen_by_another_tool(heavy_lock))
            if ends == "crashes":
                raise RuntimeError("boom")

        scheduler.run.side_effect = run
        monkeypatch.setattr(mw, "get_backend", lambda _n: MagicMock())
        monkeypatch.setattr(mw, "CoreScheduler", lambda **_kwargs: scheduler)
        monkeypatch.setattr(mw.TestWorker, "start", lambda self: None)
        window._start_test()
        window._elapsed_timer.stop()
        window._worker.run()
        [line] = seen
        assert line is not None and said_by(line)[:2] == ("corecycler-gui", os.getpid())
        assert holder_seen_by_another_tool(heavy_lock) is None
        window._worker = None


class TestARunFromStartToEnd:
    """A run started in the window over the real worker, scheduler and history; only the stress lane is played."""

    @pytest.fixture
    def go(self, window, monkeypatch):
        backend = MagicMock()
        backend.is_available.return_value = True
        backend.program_text.return_value = "08-NHM ~ Ushio 1a2b"
        monkeypatch.setattr(mw, "get_backend", lambda _name: backend)
        monkeypatch.setattr(mw.TestWorker, "start", lambda worker: (worker.run(), worker.finished.emit()))
        monkeypatch.setattr(execution, "watch_idle", lambda **kwargs: None)
        table = window._results_tab._table

        def rows() -> list[str]:
            return [table.item(row, 2).text() for row in range(table.rowCount())]

        def run(*outcomes, rounds=1, stop_on_error=False, logs=()) -> list[list[str]]:
            left, shown = list(outcomes), []

            class Played:
                def __init__(self, **wiring) -> None:
                    self.observed = wiring["observed"]

                def run(self, lanes, _config, _duration):
                    window._update_elapsed()
                    self.observed.extend(logs)
                    shown.append([*rows(), window._results_tab._failed_label.text()])
                    core, outcome = lanes[0].core_id, left.pop(0)
                    detail = "" if outcome is Outcome.PASS else "why"
                    return {core: StressResult(core_id=core, outcome=outcome, detail=detail, duration_seconds=1.0)}

            monkeypatch.setattr(scheduler_mod, "Supervisor", Played)
            monkeypatch.setattr(mw.TestWorker, "isRunning", lambda _worker: True)
            window._config_tab._cycles_spin.setValue(rounds)
            window._config_tab._stop_on_error.setChecked(stop_on_error)
            window._start_test()
            return [*shown, rows()]

        return run

    def _summary(self, window) -> list[str]:
        tab = window._results_tab
        labels = (tab._total_label, tab._passed_label, tab._failed_label, tab._unjudged_label, tab._cycle_label)
        return [label.text() for label in labels]

    @pytest.mark.req("RUN.live")
    @pytest.mark.req("RUN.verdict")
    def test_the_table_follows_each_core_and_a_refused_launch_is_no_failure_of_the_core(self, window, db, go):
        assert go(Outcome.PASS, Outcome.NOT_STARTED) == [
            ["Testing", "Pending", "Failed: 0"],
            ["Passed", "Testing", "Failed: 0"],
            ["Passed", "No verdict"],
        ]
        assert window._results_tab._table.item(1, 6).text() == "why"
        assert self._summary(window) == ["Cores: 2", "Passed: 1", "Failed: 0", "No verdict: 1", "Cycle: 1/1"]
        assert window._status_msg.text() == "Test complete"
        run = db.list_runs()[0]
        assert (run.status, run.total_cores, run.cores_passed, run.cores_failed) == ("completed", 2, 1, 0)
        assert window._config_tab._retest_btn.text() == "Retest only the 1 core that did not pass"

    @pytest.mark.req("RUN.verdict")
    def test_a_core_that_failed_round_1_stays_failed_while_and_after_round_2_passes(self, window, db, go):
        assert go(Outcome.COMPUTATION, Outcome.PASS, Outcome.PASS, Outcome.PASS, rounds=2) == [
            ["Testing", "Pending", "Failed: 0"],
            ["Failed", "Testing", "Failed: 1"],
            ["Testing", "Passed", "Failed: 1"],
            ["Failed", "Testing", "Failed: 1"],
            ["Failed", "Passed"],
        ]
        assert window._core_grid._cells[0]._state == "failed"
        assert self._summary(window) == ["Cores: 2", "Passed: 1", "Failed: 1", "No verdict: 0", "Cycle: 2/2"]
        run = db.list_runs()[0]
        assert (run.cores_passed, run.cores_failed) == (1, 1)

    @pytest.mark.req("RUN.rounds")
    def test_a_run_that_ended_itself_says_so_and_counts_no_round_it_did_not_finish(self, window, db, go):
        go(Outcome.COMPUTATION, rounds=3, stop_on_error=True)
        assert self._summary(window) == ["Cores: 2", "Passed: 0", "Failed: 1", "No verdict: 0", "Cycle: 0/3"]
        assert window._status_msg.text() == "Test ended early"
        run = db.list_runs()[0]
        assert (run.status, run.total_cores, run.cores_passed, run.cores_failed) == ("ended early", 2, 0, 1)
        assert db.get_events(run.id, event_type="cycle") == []
        assert db.get_events(run.id)[-1].message == "Ended early: 0 of 3 rounds completed"

    @pytest.mark.req("RUN.found")
    def test_a_machine_check_on_a_core_the_run_did_not_choose_is_shown_counted_and_stored(self, window, db, go):
        window._config_tab._core_boxes[1].setChecked(False)
        logged = CoreMachineCheck(cpu=9, bank=1, corrected=True, message="corrected error, bank 1", raw_ts=0.0)
        assert go(Outcome.PASS, logs=[logged]) == [["Testing", "Failed: 0"], ["Passed", "Failed"]]
        said = "machine check while core 0 was tested: corrected error, bank 1"
        table = window._results_tab._table
        assert (table.item(1, 0).text(), table.item(1, 6).text()) == ("1", said)
        assert f"[Core 1] ERROR: {said}" in window._results_tab._log.toPlainText().splitlines()
        assert window._core_grid._cells[1]._state == "failed"
        assert self._summary(window) == ["Cores: 2", "Passed: 1", "Failed: 1", "No verdict: 0", "Cycle: 1/1"]
        assert window._config_tab._retest_btn.text() == "Retest only the 1 core that did not pass"
        run = db.list_runs()[0]
        assert (run.status, run.total_cores, run.cores_passed, run.cores_failed) == ("completed", 2, 1, 1)

    @pytest.mark.req("RUN.poll")
    def test_what_is_said_of_the_machine_check_poll_stands_in_the_log_and_in_history(self, window, db, go, monkeypatch):
        def poll(say, _wait):
            say("machine-check poll raised")
            return nullcontext()

        monkeypatch.setattr(kernel, "hand_run_mce_poll", poll)
        go(Outcome.PASS, Outcome.PASS)
        assert window._results_tab._log.toPlainText().splitlines()[0] == "machine-check poll raised"
        assert "machine-check poll raised" in [event.message for event in db.get_events(db.list_runs()[0].id)]


def _until(happened, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not happened():
        assert time.monotonic() < deadline, "it never happened"
        _qapp().processEvents()
        time.sleep(0.005)


class TestARunCutInThePause:
    """A run over the real worker thread, scheduler and history, cut while it rests after its first core."""

    @pytest.fixture
    def history(self, tmp_path):
        return tmp_path / "history.db"

    @pytest.fixture
    def resting(self, monkeypatch, tmp_path, history, no_modal):
        """Starts a run whose first core ends as told and gives its window once the pause after that core began."""
        slot_errors, windows = [], []
        monkeypatch.setattr(_sys, "excepthook", lambda *raised: slot_errors.append(raised))
        no_modal.question.return_value = no_modal.StandardButton.Yes
        backend = MagicMock()
        backend.is_available.return_value = True
        backend.program_text.return_value = "08-NHM ~ Ushio 1a2b"
        monkeypatch.setattr(mw, "get_backend", lambda _name: backend)

        def start(outcome):
            pausing = threading.Event()

            class Played:
                def __init__(self, **_wiring) -> None:
                    pass

                def run(self, lanes, _config, _duration):
                    core = lanes[0].core_id
                    return {core: StressResult(core_id=core, outcome=outcome, detail="", duration_seconds=1.0)}

            def watch(**kwargs):
                if kwargs["phase"] == "inter-core idle":
                    pausing.set()
                    assert kwargs["stop_event"].wait(30)

            monkeypatch.setattr(scheduler_mod, "Supervisor", Played)
            monkeypatch.setattr(execution, "watch_idle", watch)
            window = _build(monkeypatch, tmp_path, db=HistoryDB(history))
            windows.append(window)
            window._config_tab._idle_between_spin.setValue(60)
            window._start_test()
            assert pausing.wait(20)
            return window

        yield start
        _qapp().processEvents()
        for window in windows:
            # why: Qt aborts the whole test run when a window goes away before the worker it started has ended
            if window._worker is not None:
                window._worker.scheduler.force_stop()
                window._worker.wait()
            window._history_db.close()
            window._history_db = None
        assert slot_errors == []

    def _stored(self, history) -> tuple:
        with closing(HistoryDB(history)) as db:
            [run] = db.list_runs()
            rows = [(row.core_id, row.passed, row.finished_at is not None) for row in db.get_core_results(run.id)]
        return run.status, run.total_cores, run.cores_passed, run.cores_failed, rows

    @pytest.mark.req("RUN.pause")
    def test_stop_keeps_the_pass_of_the_core_tested_before_it(self, resting, history):
        window = resting(Outcome.PASS)
        window._stop_test()
        assert window._status_msg.text() == "Stopping..."
        _until(lambda: window._worker is None)
        assert window._status_msg.text() == "Test stopped"
        assert self._stored(history) == ("stopped", 2, 1, 0, [(0, True, True)])

    @pytest.mark.req("RUN.pause")
    @pytest.mark.parametrize("leaves", ["closeEvent", "stop_tests"])
    def test_a_window_that_goes_away_first_records_all_the_run_had_to_say(self, resting, history, caplog, leaves):
        window = resting(Outcome.PASS)
        getattr(window, leaves)(*([MagicMock()] if leaves == "closeEvent" else []))
        _qapp().processEvents()
        assert self._stored(history) == ("stopped", 2, 1, 0, [(0, True, True)])
        assert [record for record in caplog.records if record.levelname == "ERROR"] == []

    @pytest.mark.req("RUN.pause")
    def test_a_failure_is_in_history_while_the_pause_after_it_still_runs(self, resting, history):
        window = resting(Outcome.COMPUTATION)
        _until(lambda: self._stored(history)[-1] == [(0, False, True)])
        window._stop_test()
        _until(lambda: window._worker is None)


class TestStopTest:
    def _stopped(self, window, logger):
        window._worker = _mock_worker()
        window._logger = logger
        window._stop_test()
        window._on_worker_finished()

    def test_stopping_without_a_worker_is_a_noop(self, window):
        window._stop_test()
        assert window._worker is None

    @pytest.mark.req("T23.history.fresh")
    @pytest.mark.parametrize("running", [True, False])
    def test_history_is_read_again_when_a_tuning_session_starts_and_when_it_ends(self, window, monkeypatch, running):
        refresh = MagicMock()
        monkeypatch.setattr(window._history_tab, "refresh", refresh)
        window._on_tuner_running_changed(running)
        assert refresh.call_count == 1

    @pytest.mark.req("RUN.pause")
    def test_a_stop_reaches_the_scheduler_at_once_and_history_once_the_run_has_ended(self, window):
        worker, logger = _mock_worker(), MagicMock()
        window._worker, window._logger = worker, logger
        window._stop_test()
        assert worker.scheduler.stop.called
        assert not logger.on_test_stopped.called
        window._on_worker_finished()
        assert (logger.on_test_stopped.call_count, logger.on_test_completed.called) == (1, False)
        assert window._logger is None

    @pytest.mark.req("RUN.pause")
    @pytest.mark.parametrize(
        ("stopped", "running", "recorded"),
        [(False, True, "on_test_stopped"), (False, False, "on_test_completed"), (True, False, "on_test_stopped")],
        ids=["it still ran", "it had just ended", "it had just been stopped"],
    )
    def test_a_window_that_goes_away_records_how_its_run_ended(self, window, stopped, running, recorded):
        logger = window._logger = MagicMock()
        window._worker = _mock_worker(running=running)
        if stopped:
            window._stop_test()
        window.stop_tests()
        assert [name for name, _args, _kwargs in logger.method_calls] == [recorded]

    @pytest.mark.req("T23.window.crash")
    def test_a_crash_while_the_window_closes_reaches_history(self, window, no_modal):
        logger = window._logger = MagicMock()
        worker = window._worker = _mock_worker()
        worker.wait.side_effect = lambda _ms: window._on_worker_crashed("boom") or True
        no_modal.question.return_value = no_modal.StandardButton.Yes
        window.close()
        assert [(name, kwargs) for name, _args, kwargs in logger.method_calls] == [
            ("on_test_stopped", {"crash": "boom"})
        ]

    def test_a_stress_test_that_cannot_be_stopped_is_logged_and_the_memory_test_still_stopped(
        self, window, monkeypatch, caplog
    ):
        window._worker, memory_stop = _mock_worker(), MagicMock()
        window._worker.scheduler.force_stop.side_effect = OSError("gone")
        monkeypatch.setattr(window._memory_tab, "force_stop", memory_stop)
        window.stop_tests()
        assert memory_stop.called
        assert "Stopping the stress test failed" in caplog.text

    def test_the_peaks_of_a_core_the_stop_cut_are_recorded(self, window):
        logger = MagicMock()
        window._core_telemetry[0] = {"max_freq": 5000.0, "max_temp": 80.0, "min_vcore": 1.1, "max_vcore": 1.3}
        self._stopped(window, logger)
        assert logger.update_core_telemetry_peaks.call_args.args == (0,)

    def test_a_failed_peak_write_is_logged_and_the_stop_still_recorded(self, window, caplog):
        logger = MagicMock()
        logger.update_core_telemetry_peaks.side_effect = OSError("db gone")
        window._core_telemetry[3] = {"max_freq": 5000.0, "max_temp": 80.0, "min_vcore": 1.1, "max_vcore": 1.3}
        with caplog.at_level("ERROR", logger="corecycler.gui.main_window"):
            self._stopped(window, logger)
        assert "Failed to record telemetry peaks of core 3" in caplog.text
        assert logger.on_test_stopped.called

    def test_a_logger_that_fails_to_record_the_end_is_surfaced(self, window, caplog):
        logger = MagicMock()
        logger.on_test_stopped.side_effect = OSError("db gone")
        with caplog.at_level("ERROR", logger="corecycler.gui.main_window"):
            self._stopped(window, logger)
        assert "Failed to record the end of the run in history" in caplog.text
        assert window._start_btn.isEnabled()


class TestCoreFinished:
    def _telemetry(self):
        return {
            "max_freq": 5000.0,
            "max_stretch_pct": 2.5,
            "core_watts": 21.0,
            "max_temp": 81.5,
            "last_vcore": 1.2,
            "min_vcore": 1.1,
            "max_vcore": 1.3,
        }

    def test_a_finished_core_logs_its_peaks(self, window):
        window._core_status_cache[0] = CoreTestStatus(core_id=0, state="passed")
        window._core_telemetry[0] = self._telemetry()
        logger = MagicMock()
        window._logger = logger
        window._on_core_finished(0, StressResult(core_id=0, outcome=Outcome.PASS, detail="", duration_seconds=10.0))
        assert logger.update_core_telemetry_peaks.called
        assert 0 not in window._core_telemetry

    @pytest.mark.req("T22.peaks")
    @pytest.mark.parametrize(
        ("unread", "line"),
        [
            ("max_temp", "[Core 0] [PASS] Peak: 5000 MHz, Max temp: unread"),
            ("max_freq", "[Core 0] [PASS] Peak: unread, Max temp: 81.5C"),
        ],
    )
    def test_a_peak_never_read_is_said_unread_and_stored_as_nothing(self, window, unread, line):
        window._core_telemetry[0] = {**self._telemetry(), "max_stretch_pct": 0.0, "core_watts": None, unread: None}
        logger = MagicMock()
        window._logger = logger
        window._on_core_finished(0, StressResult(core_id=0, outcome=Outcome.PASS, detail="", duration_seconds=10.0))
        assert window._results_tab._log.toPlainText().splitlines()[-1].startswith(line)
        stored = logger.update_core_telemetry_peaks.call_args.kwargs
        assert stored["max_temp_c" if unread == "max_temp" else "peak_freq_mhz"] is None

    def test_a_failed_peak_write_is_surfaced(self, window, caplog):
        window._core_telemetry[0] = self._telemetry()
        logger = MagicMock()
        logger.update_core_telemetry_peaks.side_effect = OSError("db gone")
        window._logger = logger
        with caplog.at_level("ERROR", logger="corecycler.gui.main_window"):
            window._on_core_finished(
                0, StressResult(core_id=0, outcome=Outcome.COMPUTATION, detail="rounding", duration_seconds=1.0)
            )
        assert "Failed to record telemetry peaks of core 0" in caplog.text

    @pytest.mark.req("T22.peaks")
    def test_a_core_s_peaks_are_those_of_its_own_test(self, window):
        window._core_telemetry[0] = self._telemetry()
        window._on_core_started(0, 1)
        assert window._core_telemetry == {}


class TestStatusSlots:
    def test_status_update_reaches_the_core_grid(self, window):
        window._on_status_updated(0, CoreTestStatus(core_id=0, state="testing"))
        assert window._core_grid._cells[0] is not None

    def test_cycle_completion_is_announced(self, window):
        window._on_cycle_completed(2)
        assert window._status_msg.text() == "Cycle 3 complete"

    def test_worker_completion_restores_the_ui(self, window):
        window._worker = _mock_worker()
        logger = window._logger = MagicMock(setup_moved=False)
        window._stop_btn.setEnabled(True)
        window._on_worker_finished()
        assert window._status_msg.text() == "Test complete"
        assert window._start_btn.isEnabled()
        assert window._worker is None
        assert window._logger is None
        logger.on_test_completed.assert_called_once_with(crash=None)

    @pytest.mark.req("T23.window.crash")
    @pytest.mark.parametrize(
        ("stopping", "recorded"), [(False, "on_test_completed"), (True, "on_test_stopped")], ids=["running", "stopping"]
    )
    def test_a_crashed_run_ends_in_history_with_its_reason(self, window, stopping, recorded):
        window._worker = _mock_worker()
        logger = window._logger = MagicMock(setup_moved=False)
        if stopping:
            window._stop_test()
        window._on_worker_crashed("boom")
        window._on_worker_finished()
        assert [(name, kwargs) for name, _args, kwargs in logger.method_calls] == [(recorded, {"crash": "boom"})]
        assert window._status_msg.text() == "Test worker crashed: boom"

    def test_a_run_whose_end_the_timer_saw_first_still_says_how_it_ended(self, window):
        window._worker = _mock_worker(running=False)
        window._update_elapsed()
        window._on_worker_finished()
        assert window._status_msg.text() == "Test complete"

    @pytest.mark.req("RUN.setup.shown")
    @pytest.mark.parametrize(("stopped", "ended"), [(False, "Test complete"), (True, "Test stopped")])
    def test_a_run_whose_setup_changed_says_so_in_the_status_bar(self, window, stopped, ended):
        window._worker = _mock_worker()
        window._logger = MagicMock(setup_moved=True)
        if stopped:
            window._stop_test()
        window._on_worker_finished()
        assert window._status_msg.text() == f"{ended}, setup changed while it ran"

    def test_a_failing_last_telemetry_write_is_logged_and_the_ui_still_restores(self, window, caplog):
        window._worker = _mock_worker()
        window._logger = MagicMock()
        window._logger.on_test_completed.side_effect = sqlite3.OperationalError("disk I/O error")
        window._on_worker_finished()
        assert window._logger is None
        assert window._start_btn.isEnabled()
        assert "Failed to record the end of the run in history" in caplog.text

    def test_worker_completion_after_a_stop_says_so(self, window):
        window._worker = _mock_worker()
        window._stop_test()
        window._on_worker_finished()
        assert window._status_msg.text() == "Test stopped"


class TestTunerAndMemoryBridges:
    @pytest.mark.req("UI5.status_bar")
    def test_the_status_bar_says_that_the_tuner_or_the_memory_test_runs_and_that_it_ended(self, window):
        window._status_msg.setText("Test complete")
        said = []
        for tell in (
            lambda: window._tuner_tab.tuner_running_changed.emit(True),
            lambda: window._tuner_tab.tuner_running_changed.emit(False),
            window._memory_tab.memory_stress_started.emit,
            window._memory_tab.memory_stress_done.emit,
        ):
            tell()
            said.append(window._status_msg.text())
        assert said == ["Auto-Tuner running", "Auto-Tuner ended", "Memory test running", "Memory test ended"]

    @pytest.mark.req("UI5.running_at_start")
    def test_a_window_opened_while_the_tuner_runs_is_locked_like_one_that_saw_it_start(self, monkeypatch, tmp_path, db):
        from PySide6.QtWidgets import QWidget

        def controls(window):
            return [(type(child).__name__, child.isEnabled()) for child in window.findChildren(QWidget)]

        watching = _pr23_window(monkeypatch, tmp_path, db)
        free = controls(watching)
        monkeypatch.setattr(tuner_tab, "running_driver", lambda: 4242)
        watching._tuner_tab.refresh()
        opened = _pr23_window(monkeypatch, tmp_path, db)
        assert controls(opened) == controls(watching) != free
        assert opened._status_msg.text() == watching._status_msg.text() == "Auto-Tuner running"
        watching._history_db = opened._history_db = None

    @pytest.mark.req("UI5.running_at_start")
    def test_a_window_opened_while_the_tuner_runs_shows_its_cores_like_one_that_saw_it_start(
        self, monkeypatch, tmp_path, db
    ):
        def cores(window):
            cells = window._core_grid._cells.values()
            return [(cell._status_label.text(), cell._telemetry_label.text()) for cell in cells]

        save_machine_session(db, tmp_path, "running")
        watching = _pr23_window(monkeypatch, tmp_path, db)
        untouched = cores(watching)
        monkeypatch.setattr(tuner_tab, "running_driver", lambda: 4242)
        watching._tuner_tab.refresh()
        opened = _pr23_window(monkeypatch, tmp_path, db)
        assert cores(opened) == cores(watching) != untouched
        watching._history_db = opened._history_db = None

    @pytest.mark.req("RUN.live")
    def test_a_deleted_session_leaves_none_of_its_cores_on_the_auto_tuner_tab_or_in_the_core_list(
        self, window, db, tmp_path
    ):
        def shown():
            tab = window._tuner_tab
            cells = window._core_grid._cells.values()
            listed = [(cell._status_label.text(), cell._detail_label.text()) for cell in cells]
            return tab._cores.rowCount(), tab._events.toPlainText().count("line of session"), listed

        saved, gone = {}, []
        window._tuner_tab.tuner_core_gone.connect(gone.append)
        for session, cores in ((1, 1), (2, 2)):
            saved[session] = save_machine_session(db, tmp_path, "completed", session, cores=cores)
            db.insert_tuner_event(session, f"line of session {session}", this_boot())
        phase = tuner_phase_label(saved[1].cores[0].phase)
        of_the_tuner = (phase, f"tuner {saved[1].cores[0].value}")
        window._tuner_tab.refresh()
        assert shown() == (2, 1, [of_the_tuner, (phase, f"tuner {saved[2].cores[1].value}")])
        for session, left in ((2, (1, 1, [of_the_tuner, ("Pending", "")])), (1, (0, 0, [("Pending", "")] * 2))):
            db.delete_tuner_session(session)
            window._tuner_tab.refresh()
            window._tuner_tab.refresh()
            assert shown() == left
        assert gone == [1, 0]
        assert window._tuner_tab._status.text() == "No tuning session"

    @pytest.mark.req("RUN.live")
    def test_a_session_deleted_before_the_window_saw_its_driver_end_leaves_none_of_its_cores_in_the_core_list(
        self, window, db, tmp_path, monkeypatch
    ):
        save_machine_session(db, tmp_path, "running", 1)
        monkeypatch.setattr(tuner_tab, "running_driver", lambda: 4242)
        window._tuner_tab.refresh()
        assert window._core_grid._cells[0]._detail_label.text().startswith("tuner ")
        monkeypatch.setattr(tuner_tab, "running_driver", lambda: None)
        db.delete_tuner_session(1)
        window._tuner_tab.refresh()
        cells = window._core_grid._cells.values()
        assert [(cell._status_label.text(), cell._detail_label.text()) for cell in cells] == [("Pending", "")] * 2

    @pytest.mark.req("RUN.live")
    def test_a_session_that_goes_after_a_test_by_hand_leaves_that_test_s_results_in_the_core_list(
        self, window, db, tmp_path
    ):
        save_machine_session(db, tmp_path, "completed", 1)
        window._tuner_tab.refresh()
        window._core_grid.reset()
        window._core_grid.update_core_status(1, CoreTestStatus(core_id=1, state="failed", errors=1))
        db.delete_tuner_session(1)
        window._tuner_tab.refresh()
        assert [cell._status_label.text() for cell in window._core_grid._cells.values()] == ["Pending", "Failed (1e)"]

    @pytest.mark.req("RUN.live")
    def test_a_session_left_after_one_is_deleted_leaves_the_results_of_a_test_by_hand_in_the_core_list(
        self, window, db, tmp_path
    ):
        def listed():
            cells = window._core_grid._cells.values()
            return [(cell._status_label.text(), cell._detail_label.text()) for cell in cells]

        def of_the_tuner(session):
            return [(tuner_phase_label(Phase.PROVEN), f"tuner {record.value}") for record in session.cores]

        started = save_machine_session(db, tmp_path, "completed", 1)
        proven = tuple(replace(record, phase=Phase.PROVEN, value=-2 - record.core) for record in started.cores)
        older = replace(started, cores=proven)
        newest = replace(older, session_id=2, cores=tuple(replace(r, value=r.value - 1) for r in proven))
        store = Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None))
        for session in (older, newest):
            store.save(session, this_boot())
        window._tuner_tab.refresh()
        assert listed() == of_the_tuner(newest)
        window._core_grid.reset()
        window._core_grid.update_core_status(1, CoreTestStatus(core_id=1, state="failed", errors=1))
        db.delete_tuner_session(2)
        window._tuner_tab.refresh()
        assert listed() == [("Pending", ""), ("Failed (1e)", "")]
        window._core_grid.reset()
        window._tuner_tab.tell_cores_again()
        assert listed() == of_the_tuner(older)

    @pytest.mark.req("RUN.live")
    def test_a_memory_test_shows_on_every_core_also_on_one_the_tuner_had_worked_at(self, window):
        window._on_tuner_core_info(1, -30, "confirm")
        said = []
        for tell in (window._on_memory_stress_started, window._on_memory_stress_done):
            tell()
            said.append([cell._status_label.text() for cell in window._core_grid._cells.values()])
        assert said == [["Mem stress"] * 2, ["Pending"] * 2]

    @pytest.mark.req("RUN.live")
    def test_the_tuner_starts_the_grid_with_nothing_left_of_a_test_by_hand_and_ends_leaving_its_own(self, window):
        def shown():
            return [cell._status_label.text() for cell in window._core_grid._cells.values()]

        for core, state in ((0, "passed"), (1, "failed")):
            window._core_grid.update_core_status(core, CoreTestStatus(core_id=core, state=state))
        window._memory_tab._stress_worker = _mock_worker(running=False)
        window._tuner_tab.tuner_running_changed.emit(True)
        assert shown() == ["Pending", "Pending"]
        window._on_tuner_core_update(1, "passed")
        window._tuner_tab.tuner_running_changed.emit(False)
        assert shown() == ["Pending", "Passed"]
        window._memory_tab._stress_worker = None

    @pytest.mark.req("RUN.live")
    @pytest.mark.parametrize("memory", [False, True], ids=["a core test", "a memory test"])
    @pytest.mark.parametrize("judged", [True, False], ids=["after its first result", "before its first result"])
    def test_an_abort_beside_a_test_of_this_window_leaves_the_test_its_grid_its_status_and_its_locks(
        self, window, memory, judged
    ):
        def shown():
            return [
                (cell._status_label.text(), cell._telemetry_label.text()) for cell in window._core_grid._cells.values()
            ]

        window._tuner_tab.set_test_running(True)
        window._memory_tab.set_test_running(not memory)
        window._start_btn.setEnabled(False)
        if memory:
            window._memory_tab._stress_worker = _mock_worker()
        else:
            window._worker = _mock_worker()
        if judged:
            window._core_grid.update_core_status(0, CoreTestStatus(core_id=0, state="failed"))
        window._status_msg.setText("Testing...")
        read = MagicMock()
        window._smu_tab.read_core = read
        before = shown()
        for running in (True, False):
            window._tuner_tab.tuner_running_changed.emit(running)
            window._on_tuner_core_update(0, "passed")
            window._on_tuner_core_elapsed(1, 12.5)
            window._on_tuner_core_info(0, -30, "proven")
            assert (shown(), window._status_msg.text(), window._start_btn.isEnabled()) == (before, "Testing...", False)
            assert (window._smu_tab._tuner_active, window._memory_tab._external_test_running) == (running, not memory)
        assert read.call_args_list == [((0,),)] * 2
        window._worker = window._memory_tab._stress_worker = None

    @pytest.mark.req("RUN.live")
    @pytest.mark.parametrize("running", [True, False])
    def test_a_test_that_ends_while_the_tuner_runs_leaves_the_starters_locked(self, window, monkeypatch, running):
        monkeypatch.setattr(tuner_tab, "running_driver", lambda: 4242 if running else None)
        window._worker = _mock_worker()
        window._start_btn.setEnabled(False)
        window._cleanup_worker()
        assert (window._start_btn.isEnabled(), window._memory_tab._external_test_running) == (not running, running)

    @pytest.mark.req("RUN.live")
    def test_the_core_grid_shows_how_long_the_tuner_s_test_of_a_core_has_run(self, window):
        window._on_tuner_core_elapsed(1, 12.5)
        cell = window._core_grid._cells[1]
        assert (cell._status_label.text(), cell._time_label.text()) == ("Testing", "12s")

    def test_memory_stress_completion_releases_the_starters(self, window):
        window._start_btn.setEnabled(False)
        window._on_memory_stress_done()
        assert window._start_btn.isEnabled()

    def test_memory_stress_completion_keeps_start_locked_during_a_run(self, window):
        window._worker = _mock_worker()
        window._on_memory_stress_done()
        assert not window._start_btn.isEnabled()

    def test_a_loaded_profile_switches_to_the_curve_tuner(self, window):
        window._on_load_co_profile({0: -30})
        assert window._tabs.currentWidget() is window._smu_tab

    @pytest.mark.req("S1.load.shaper")
    def test_a_loaded_curve_shaper_reaches_the_curve_tuner(self, window):
        bands = ((0, 0, 0), (-30, -27, -12), (0, 0, 0), (0, 0, 0), (0, 0, 0))
        window._history_tab.load_profile_requested.emit({0: -20})
        window._history_tab.load_shaper_requested.emit(bands)
        assert tuple(tuple(spin.value() for spin in spins) for spins in window._smu_tab._shaper_spins) == bands


class TestOneTick:
    def test_one_timer_on_the_poll_interval_feeds_every_view_the_same_tick(self, monkeypatch, tmp_path, db):
        window = _build(monkeypatch, tmp_path, db=db, settings=_settings(tmp_path, poll_interval=0.25))
        assert window._tick_timer.isActive()
        assert window._tick_timer.interval() == 250
        window._monitor_tab.on_tick = MagicMock()
        window._memory_tab.on_tick = MagicMock()
        window._active_test_core = 0
        window._on_tick()
        tick = window._monitor_tab.on_tick.call_args.args[0]
        window._memory_tab.on_tick.assert_called_once_with(tick)
        assert window._core_telemetry[0]["max_freq"] == 4500.0
        assert window._ticker.core_ids == tuple(window._topology.cores)
        window._history_db = None


class TestElapsedWatchdog:
    def test_without_a_worker_nothing_happens(self, window):
        window._update_elapsed()
        assert window._status_msg.text() == "Ready"

    def test_a_worker_that_exited_is_cleaned_up(self, window):
        window._worker = _mock_worker(running=False)
        window._stop_btn.setEnabled(True)
        window._update_elapsed()
        assert window._worker is None
        assert "worker exited unexpectedly" in window._status_msg.text()

    def test_telemetry_for_an_unknown_core_is_skipped(self, window):
        window._active_test_core = 99
        window._feed_core_grid_telemetry(window._ticker.read([]))
        assert window._core_telemetry == {}

    @pytest.mark.req("T34.telemetry", "O19.stretch")
    def test_a_telemetry_sample_records_the_boost_ceiling_the_core_s_bar_shows(self, window):
        window._sensors.give(tctl=65.0, tccd=((0, 72.0),), vcore=1.2)
        logger = MagicMock()
        window._logger = logger
        window._active_test_core = 0
        read = (0, 4510.0, 4420.0, 100.0, 1.19)
        window._topology.cores[0] = replace(window._topology.cores[0], logical_cpus=(8, 0))
        tick = a_tick(
            window._sensors,
            clocks={0: 4500.0, 8: 4400.0},
            ceilings={0: 5100.0, 8: 5200.0},
            cores=((1, 4000.0, 3900.0, 50.0, 1.0), read),
            stretch={0: 2.0, 8: 9.0},
        )
        window._feed_core_grid_telemetry(tick)
        logger.record_telemetry_sample.assert_called_once_with(
            0, 4500.0, 72.0, 1.2, effective_max_mhz=5200.0, core_read=read
        )
        assert window._core_telemetry[0]["max_freq"] == 4500.0
        assert window._core_telemetry[0]["max_stretch_pct"] == 2.0

    def test_a_failing_telemetry_write_is_logged_once_and_its_recovery_is_logged(self, window, caplog):
        window._logger = MagicMock()
        window._logger.record_telemetry_sample.side_effect = [sqlite3.OperationalError("disk full")] * 2 + [None]
        window._active_test_core = 0
        with caplog.at_level("INFO", logger="corecycler.gui.main_window"):
            for _ in range(3):
                window._feed_core_grid_telemetry(window._ticker.read([]))
        assert caplog.text.count("disk full") == 1
        assert "recorded again" in caplog.text

    @pytest.mark.req("T22.peaks")
    def test_the_peaks_keep_the_highest_reading_and_skip_an_unread_one(self, window):
        window._active_test_core = 0
        for clocks, tccd in (({0: 4500.0, 8: 4500.0}, 72.0), ({0: 4400.0, 8: 4400.0}, 65.0), ({}, None)):
            window._sensors.give(tctl=tccd, tccd=() if tccd is None else ((0, tccd),))
            window._ticker.clocks.clocks = clocks
            window._feed_core_grid_telemetry(window._ticker.read([]))
        peaks = window._core_telemetry[0]
        assert (peaks["max_freq"], peaks["max_temp"]) == (4500.0, 72.0)

    @pytest.mark.req("T23.window.ccd")
    def test_a_core_whose_own_ccd_was_not_read_records_none_never_tctl_or_ccd_0(self, window):
        window._logger = MagicMock()
        window._active_test_core = 0
        window._sensors.give(tctl=65.0, tccd=((1, 59.0),))
        window._feed_core_grid_telemetry(window._ticker.read([]))
        assert window._logger.record_telemetry_sample.call_args.args[2] is None
        window._topology.cores[0] = replace(window._topology.cores[0], ccd=None)
        window._sensors.give(tctl=65.0, tccd=((0, 72.0),))
        window._feed_core_grid_telemetry(window._ticker.read([]))
        assert window._logger.record_telemetry_sample.call_args.args[2] is None

    def test_a_vermeer_whose_only_ccd_is_physical_ccd_1_shows_every_core_its_tccd2_reading(
        self, monkeypatch, tmp_path, db
    ):
        win = _pr23_window(monkeypatch, tmp_path, db)
        win._logger = MagicMock()
        win._active_test_core = 2
        win._sensors.give(tctl=70.0, tccd=((1, 66.0),))
        tick = win._ticker.read([])
        win._feed_core_grid_telemetry(tick)
        win._monitor_tab.on_tick(tick)
        assert win._logger.record_telemetry_sample.call_args.args[2] == 66.0
        assert win._monitor_tab._per_core_bars[2]._temp == 66.0
        assert win._monitor_tab._ccd_temp_labels[1].text() == "CCD1: 66.0°C"
        win._history_db = None

    def test_a_core_with_no_temperature_read_records_none_not_zero(self, window):
        window._sensors.give()
        window._logger = MagicMock()
        window._active_test_core = 0
        window._feed_core_grid_telemetry(window._ticker.read([]))
        assert window._logger.record_telemetry_sample.call_args.args[2] is None
        assert window._core_telemetry[0]["max_temp"] is None


class TestToolbar:
    @pytest.mark.req("T23.window.toolbar")
    def test_no_menu_offers_to_hide_start_and_stop(self, window):
        menu = window.createPopupMenu()
        shown = [action.text() for action in menu.actions() if action.isVisible()] if menu else []
        assert shown == []


class TestProfileIo:
    def test_a_cancelled_save_writes_nothing(self, window, tmp_path):
        with patch("corecycler.gui.main_window.QFileDialog.getSaveFileName", return_value=("", "")):
            window._save_profile()
        assert not list(tmp_path.glob("*.json"))

    def test_a_profile_is_saved(self, window, tmp_path):
        out = tmp_path / "profile.json"
        with patch(
            "corecycler.gui.main_window.QFileDialog.getSaveFileName",
            return_value=(str(out), ""),
        ):
            window._save_profile()
        written = json.loads(out.read_text())
        assert written["seconds_per_core"] == window._config_tab.get_profile().seconds_per_core

    def test_a_failed_save_is_reported(self, window, tmp_path, no_modal, monkeypatch):
        import corecycler.config.settings as settings

        def _boom(*_args, **_kwargs):
            raise OSError("read-only")

        monkeypatch.setattr(settings, "save_profile", _boom)
        with patch(
            "corecycler.gui.main_window.QFileDialog.getSaveFileName",
            return_value=(str(tmp_path / "p.json"), ""),
        ):
            window._save_profile()
        assert "Failed to save profile" in no_modal.warning.call_args.args[2]

    def test_a_cancelled_load_changes_nothing(self, window):
        before = window._config_tab.get_profile()
        with patch("corecycler.gui.main_window.QFileDialog.getOpenFileName", return_value=("", "")):
            window._load_profile()
        assert window._config_tab.get_profile() == before

    def test_a_profile_is_loaded(self, window, tmp_path):
        src = tmp_path / "profile.json"
        profile = window._config_tab.get_profile()
        profile.seconds_per_core = 123
        save_profile(profile, src)
        with patch(
            "corecycler.gui.main_window.QFileDialog.getOpenFileName",
            return_value=(str(src), ""),
        ):
            window._load_profile()
        assert window._config_tab.get_profile().seconds_per_core == 123

    @pytest.mark.req("T23.config.load")
    def test_a_profile_the_form_cannot_show_is_refused_naming_each_field(self, window, tmp_path, no_modal):
        src = tmp_path / "profile.json"
        before = window._config_tab.get_profile()
        save_profile(replace(before, max_temperature=40.0), src)
        with patch(
            "corecycler.gui.main_window.QFileDialog.getOpenFileName",
            return_value=(str(src), ""),
        ):
            window._load_profile()
        assert no_modal.warning.call_args.args[1:] == (
            "Profile not loaded",
            "Temperature limit: the profile has 40.0, the form would show 50.0",
        )
        assert window._config_tab.get_profile() == before

    @pytest.mark.req("T23.config.load")
    def test_a_saved_profile_the_form_cannot_show_is_not_loaded_at_start_and_the_status_says_why(
        self, monkeypatch, tmp_path, db
    ):
        settings = _settings(tmp_path, profiles=[TestProfile(max_temperature=40.0)])
        window = _build(monkeypatch, tmp_path, db=db, settings=settings)
        assert window._status_msg.text() == (
            "Saved profile not loaded: Temperature limit: the profile has 40.0, the form would show 50.0"
        )
        assert window._config_tab.get_profile().max_temperature == 95.0
        window._history_db = None

    @pytest.mark.req("T23.config.load")
    def test_the_window_opens_over_a_saved_profile_with_a_program_this_build_does_not_have(
        self, monkeypatch, tmp_path, db
    ):
        settings = _settings(tmp_path, profiles=[TestProfile(backend="gone", seconds_per_core=60)])
        window = _build(monkeypatch, tmp_path, db=db, settings=settings)
        assert window._status_msg.text() == "Saved profile not loaded: Program: the form cannot take 'gone'"
        assert window._config_tab.get_profile().seconds_per_core == 600
        window._history_db = None

    def test_a_failed_load_is_reported(self, window, tmp_path, no_modal):
        with patch(
            "corecycler.gui.main_window.QFileDialog.getOpenFileName",
            return_value=(str(tmp_path / "missing.json"), ""),
        ):
            window._load_profile()
        assert "Failed to load profile" in no_modal.warning.call_args.args[2]


class TestCloseEvent:
    def test_an_idle_window_closes_cleanly(self, window, caplog):
        event = MagicMock()
        window.closeEvent(event)
        assert event.accept.called
        assert window._ticker.closed
        assert not window._tick_timer.isActive()
        assert [record.message for record in caplog.records if record.levelname == "ERROR"] == []

    def test_a_declined_close_is_cancelled(self, window, no_modal):
        window._worker = _mock_worker()
        no_modal.question.return_value = no_modal.StandardButton.No
        event = MagicMock()
        window.closeEvent(event)
        assert event.ignore.called
        assert not event.accept.called

    def test_an_accepted_close_force_stops_the_worker(self, window, no_modal):
        worker = _mock_worker()
        window._worker = worker
        logger = MagicMock()
        window._logger = logger
        window._core_telemetry[2] = {"max_freq": 5100.0, "max_temp": 82.0, "min_vcore": 1.1, "max_vcore": 1.3}
        no_modal.question.return_value = no_modal.StandardButton.Yes
        event = MagicMock()
        window.closeEvent(event)
        assert logger.update_core_telemetry_peaks.call_args.args == (2,)
        assert logger.on_test_stopped.called
        assert worker.scheduler.force_stop.called
        assert worker.terminate.called
        longest_stop_s = execution.STOP_GRACE_SECONDS + execution.KILL_WAIT_SECONDS
        assert [call.args for call in worker.wait.call_args_list] == [(1000 * (longest_stop_s + 5),), (2000,)]
        assert event.accept.called


HALF_SCREEN = 960


def _whole_text_shown(label) -> bool:
    if label.wordWrap():
        return label.isVisible() and label.heightForWidth(label.width()) <= label.height()
    return label.isVisible() and label.fontMetrics().horizontalAdvance(label.text()) <= label.width()


@pytest.mark.req("T23.halfscreen")
def test_the_window_fits_a_half_screen_tile_and_keeps_its_text(monkeypatch, tmp_path, db):
    from PySide6.QtWidgets import QApplication, QLabel, QScrollArea

    win = _build(monkeypatch, tmp_path, db=db, topology=_topo(16))
    win.show()
    win._tabs.setCurrentWidget(win._tuner_tab)
    scroll = win._tuner_tab.findChild(QScrollArea)
    for advanced in (False, True):
        win._tuner_tab._advanced_toggle.setChecked(advanced)
        QApplication.processEvents()
        narrowest = win.minimumSizeHint().width()
        assert narrowest <= HALF_SCREEN - 20
        win.resize(narrowest, 1000)
        QApplication.processEvents()
        assert scroll.viewport().width() >= scroll.widget().minimumSizeHint().width() > 0
        texts = [label for label in win.centralWidget().findChildren(QLabel) if label.isVisible() and label.text()]
        assert texts
        assert [label.text() for label in texts if not _whole_text_shown(label)] == []
    warnings = [label for label in win.statusBar().findChildren(QLabel) if label.toolTip()]
    assert warnings
    assert all(label.isVisible() and label.width() > 0 for label in warnings)
    win._history_db = None


@pytest.mark.req("T22.F9", "T23.halfscreen")
def test_a_running_all_core_test_on_sixteen_cores_shows_its_whole_line_without_widening_the_window(
    monkeypatch, tmp_path, db
):
    from PySide6.QtWidgets import QApplication

    from corecycler.smu.writer_lock import co_writer
    from tests._machine import this_boot

    win = _build(monkeypatch, tmp_path, db=db, topology=_topo(16))
    win.show()
    win._tabs.setCurrentWidget(win._tuner_tab)
    saved = save_machine_session(db, tmp_path, "running")
    vector = json.dumps([[core, -10 - core] for core in range(16)])

    def refreshed() -> int:
        for _ in range(2):
            win._tuner_tab.refresh()
            QApplication.processEvents()
        return win.minimumSizeHint().width()

    with co_writer(record=True):
        one = db.insert_tuner_test(
            saved.session_id, this_boot(), 1, "search", "1t", "1t", 0, -10, vector, "[8]", 60.0, "{}"
        )
        one_core = refreshed()
        db.end_tuner_test(one, "pass", 60.0, "[]", None, "{}", "", "[]", "")
        db.insert_tuner_test(
            saved.session_id,
            this_boot(),
            2,
            "steady",
            "hot",
            "1t",
            0,
            -10,
            vector,
            json.dumps(list(range(32))),
            300.0,
            "{}",
        )
        all_core = refreshed()
        line = win._tuner_tab._test
        assert line.text().startswith("Testing cpus 0-31, cores 0 at -10, 1 at -11, ")
        assert all_core <= min(one_core, HALF_SCREEN - 20)
        win.resize(win.minimumSizeHint().width(), 1000)
        QApplication.processEvents()
        assert _whole_text_shown(line)
    win._history_db = None


@pytest.mark.req("T22.F19", "T23.halfscreen")
@pytest.mark.parametrize(
    ("stored", "read", "said"),
    [
        (
            "F12",
            "unreadable: Input/output error",
            "BIOS version unreadable: Input/output error, so a change cannot be judged",
        ),
        ("", "F12", "BIOS version F12, none recorded before, so a change cannot be judged"),
        ("F12", "", "BIOS version absent, F12 recorded before, so a change cannot be judged"),
    ],
    ids=["unreadable", "not-recorded-before", "absent-now"],
)
def test_an_unjudged_bios_version_is_said_whole_in_history_without_widening_the_window(
    monkeypatch, tmp_path, db, stored, read, said
):
    from PySide6.QtWidgets import QApplication

    from corecycler.history import context

    db.create_context(context.TuningContextRecord(bios_version=stored))
    monkeypatch.setattr(context, "read_bios_version", lambda _path: read)
    win = _build(monkeypatch, tmp_path, db=db, topology=_topo(16), bios=context.detect_bios_change)
    win.show()
    win._tabs.setCurrentWidget(win._history_tab)
    QApplication.processEvents()
    label = win._history_tab._bios_label
    assert label.text() == said
    narrowest = win.minimumSizeHint().width()
    assert narrowest <= HALF_SCREEN - 20
    win.resize(narrowest, 1000)
    QApplication.processEvents()
    assert _whole_text_shown(label)
    win._history_db = None


@pytest.mark.req("T23.halfscreen")
def test_history_counts_the_runs_of_every_state_on_whole_words_without_widening_the_window(monkeypatch, tmp_path, db):
    from PySide6.QtWidgets import QApplication

    from corecycler.gui.style import SESSION_STATUS_LABELS

    win = _build(monkeypatch, tmp_path, db=db, topology=_topo(16))
    win.show()
    win._tabs.setCurrentWidget(win._history_tab)
    QApplication.processEvents()
    empty = win.minimumSizeHint().width()
    for status in SESSION_STATUS_LABELS:
        db.create_run(RunRecord(status=status, backend="mprime", stress_mode="SSE"))
    win._history_tab.refresh()
    QApplication.processEvents()
    label = win._history_tab._counts_label
    assert [
        name for name in SESSION_STATUS_LABELS.values() if f"{name}: 1".replace(" ", "&nbsp;") not in label.text()
    ] == []
    narrowest = win.minimumSizeHint().width()
    assert narrowest == empty <= HALF_SCREEN - 20
    for width, lines in ((narrowest, 2), (2400, 1)):
        win.resize(width, 1000)
        QApplication.processEvents()
        assert _whole_text_shown(label)
        assert (label.heightForWidth(label.width()) > label.fontMetrics().height() * 3 // 2) is (lines > 1)
    win._history_db = None


@pytest.mark.req("T23.halfscreen")
def test_a_long_message_in_the_status_bar_is_told_whole_by_its_tooltip_and_does_not_widen_the_window(
    monkeypatch, tmp_path, db
):
    from PySide6.QtWidgets import QApplication

    win = _build(monkeypatch, tmp_path, db=db)
    win.show()
    QApplication.processEvents()
    ready = win.minimumSizeHint().width()
    for reason in (", ".join(["a reason of the usual length"] * 12), "boom"):
        win._on_worker_crashed(reason)
        QApplication.processEvents()
        said = f"Test worker crashed: {reason}"
        assert (win._status_msg.text(), win._status_msg.toolTip()) == (said, said)
        assert win.minimumSizeHint().width() == ready <= HALF_SCREEN - 20
    lines = "a reason\nin three\nlines"
    win._on_worker_crashed(lines)
    assert win._status_msg.text() == "Test worker crashed: a reason in three lines"
    assert win._status_msg.toolTip() == f"Test worker crashed: {lines}"
    win._history_db = None


@pytest.mark.req("T23.halfscreen")
def test_a_pause_reason_that_names_every_core_is_shown_whole_without_widening_the_window(monkeypatch, tmp_path, db):
    from PySide6.QtWidgets import QApplication

    from tests._machine import this_boot

    reads = "; ".join(f"core {core} reads -12, was -20" for core in range(16))
    saved = save_machine_session(db, tmp_path, "paused")
    db.insert_tuner_event(saved.session_id, f"outside_write: {reads}", this_boot(), "paused")
    win = _build(monkeypatch, tmp_path, db=db, topology=_topo(16))
    win.show()
    win._tabs.setCurrentWidget(win._tuner_tab)
    QApplication.processEvents()
    line = win._tuner_tab._status
    assert line.text().endswith(reads)
    narrowest = win.minimumSizeHint().width()
    assert narrowest <= HALF_SCREEN - 20
    win.resize(narrowest, 1000)
    QApplication.processEvents()
    assert _whole_text_shown(line)
    assert line.toolTip() == line.text()
    save_machine_session(db, tmp_path, "completed", saved.session_id)
    win._tuner_tab.refresh()
    assert line.toolTip() == line.text() == f"Session {saved.session_id}: Completed"
    win._history_db = None


@pytest.mark.req("T23.halfscreen")
def test_a_window_without_a_database_fits_a_half_screen_tile_and_says_so_whole(monkeypatch, tmp_path):
    from PySide6.QtWidgets import QApplication

    def malformed():
        raise sqlite3.DatabaseError("database disk image is malformed")

    win = _build(monkeypatch, tmp_path, db_factory=malformed, topology=_topo(16))
    win.show()
    narrowest = win.minimumSizeHint().width()
    assert narrowest <= HALF_SCREEN - 20
    win.resize(narrowest, 1000)
    for tab, line in ((win._tuner_tab, win._tuner_tab._status), (win._history_tab, win._history_tab._total_label)):
        win._tabs.setCurrentWidget(tab)
        QApplication.processEvents()
        assert line.text().startswith("History is off: ")
        assert _whole_text_shown(line)


@pytest.mark.req("UI5.core_list")
@pytest.mark.parametrize(("cores", "scrolls"), [(16, False), (96, True)])
def test_the_core_list_never_stretches_the_window_and_shows_every_core_whole(monkeypatch, tmp_path, db, cores, scrolls):
    from PySide6.QtCore import QPoint, QRect, Qt
    from PySide6.QtWidgets import QApplication

    win = _build(monkeypatch, tmp_path, db=db, topology=_topo(cores))
    win.resize(1024, 720)
    win.show()
    for core in range(cores):
        win._on_tuner_core_info(core, -50, "fine")
        win._on_tuner_core_elapsed(core, 3599.0)
    for _ in range(4):
        QApplication.processEvents()
    assert win.size().toTuple() == (1024, 720)
    assert win.minimumSizeHint().width() <= HALF_SCREEN
    grid = win._core_grid
    viewport = grid.parentWidget()
    panel = viewport.parentWidget()
    assert panel.verticalScrollBar().isVisible() is scrolls
    assert panel.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert grid.width() == viewport.width() == 200
    for cell in (grid._cells[0], grid._cells[cores - 1]):
        panel.ensureWidgetVisible(cell)
        QApplication.processEvents()
        assert viewport.rect().contains(QRect(cell.mapTo(viewport, QPoint(0, 0)), cell.size()))
    win.resize(1024, 30 * cores + 720)
    for _ in range(4):
        QApplication.processEvents()
    assert (panel.verticalScrollBar().isVisible(), panel.width()) == (False, 200)
    win._history_db = None


@pytest.mark.req("UI5.core_list")
def test_the_lines_above_the_core_list_wrap_the_same_with_and_without_its_scroll_bar(monkeypatch, tmp_path, db):
    from PySide6.QtWidgets import QApplication, QLabel

    win = _build(monkeypatch, tmp_path, db=db, topology=_topo(96))
    win.show()
    bar = win._core_grid.parentWidget().parentWidget().verticalScrollBar()
    above = [label for label in win.findChildren(QLabel) if label.text().startswith(("Test 8C X3D", "96C/192T"))]
    shown = []
    for height in (720, 30 * 96 + 720):
        win.resize(1024, height)
        for _ in range(4):
            QApplication.processEvents()
        shown.append((bar.isVisible(), [label.width() for label in above]))
    assert shown == [(True, [200, 200]), (False, [200, 200])]
    win._history_db = None


@pytest.mark.req("T23.halfscreen")
def test_a_chosen_session_or_run_is_described_whole_without_widening_the_window(monkeypatch, tmp_path, db):
    from PySide6.QtWidgets import QApplication

    for number, words in enumerate((160, 130, 99, 1), 1):
        cpu = "AMD " * words
        save_machine_session(db, tmp_path, "completed", number, cpu)
        db.create_run(RunRecord(status="completed", backend="mprime", stress_mode="SSE", cpu_model=cpu))
    win = _build(monkeypatch, tmp_path, db=db, topology=_topo(16))
    win.show()
    history = win._history_tab
    win._tabs.setCurrentWidget(history)

    def described_whole() -> bool:
        for _ in range(4):
            QApplication.processEvents()
        return win.height() == 700 and _whole_text_shown(history._detail_info)

    for view in (history.VIEW_TUNER, history.VIEW_ALL):
        history._view_select.setCurrentIndex(history._view_select.findData(view))
        history._runs_table.clearSelection()
        QApplication.processEvents()
        assert history._detail_info.text() == "Select a run to view details"
        history._runs_table.selectRow(3)
        for divider in ([1, 1], [10000, 1]):
            for width in (2000, HALF_SCREEN - 20):
                win.resize(width, 700)
                history._splitter.setSizes(divider)
                assert described_whole()
                lengths, heights = [], []
                for row in range(4):
                    history._runs_table.selectRow(row)
                    assert described_whole()
                    lengths.append(len(history._detail_info.text()))
                    heights.append(history._detail_info.height())
                assert (lengths, heights) == (sorted(set(lengths)), sorted(heights))
                assert heights[0] < heights[-1]
    win._history_db = None


@pytest.mark.req("T23.halfscreen")
def test_the_monitor_tab_with_every_power_limit_fits_a_half_screen_tile(monkeypatch, tmp_path, db):
    from PySide6.QtWidgets import QApplication, QLabel

    from corecycler.smu.pmtable import PMTableData

    win = _build(monkeypatch, tmp_path, db=db, topology=_topo(16))
    win.show()
    win._tabs.setCurrentWidget(win._monitor_tab)
    pm = PMTableData(ppt_limit_w=200.0, tdc_limit_a=160.0, edc_limit_a=225.0, ppt_value_w=120.0, tdc_value_a=90.0)
    win._monitor_tab.on_tick(a_tick(pm=pm))
    QApplication.processEvents()
    narrowest = win.minimumSizeHint().width()
    assert narrowest <= HALF_SCREEN - 20
    win.resize(narrowest, 1000)
    QApplication.processEvents()
    texts = [label for label in win._monitor_tab.findChildren(QLabel) if label.isVisible() and label.text()]
    assert "EDC: unread/225A" in [label.text() for label in texts]
    assert [label.text() for label in texts if not _whole_text_shown(label)] == []
    win._history_db = None


@pytest.mark.req("T23.startstop")
def test_the_toolbar_s_start_and_stop_are_plain_words_on_one_line(monkeypatch, tmp_path, db):
    from PySide6.QtWidgets import QApplication

    win = _build(monkeypatch, tmp_path, db=db)
    win.show()
    QApplication.processEvents()
    start, stop = win._start_btn, win._stop_btn
    assert start.text().isascii() and stop.text().isascii()
    assert start.text().split()[0] == "Start" and stop.text().split()[0] == "Stop"
    assert (start.y(), start.height()) == (stop.y(), stop.height())
    win._history_db = None


@pytest.mark.req("T23.style")
def test_a_style_fallback_is_said_in_the_status_bar(monkeypatch, tmp_path, db):
    from PySide6.QtWidgets import QApplication, QLabel

    win = _build(monkeypatch, tmp_path, db=db)
    win.show()
    win.show_style_fallback(None)
    QApplication.processEvents()
    assert not [label for label in win.statusBar().findChildren(QLabel) if "Fusion" in label.text()]
    win.show_style_fallback("system Qt style crashed in a probe (SIGSEGV)")
    QApplication.processEvents()
    said = [label for label in win.statusBar().findChildren(QLabel) if "Fusion" in label.text()]
    assert [label.toolTip() for label in said] == ["system Qt style crashed in a probe (SIGSEGV): running in Fusion"]
    assert said[0].isVisible()
    win._history_db = None


@pytest.mark.req("RUN.live")
@pytest.mark.parametrize("opened", ["while a test is in flight", "between two tests"])
def test_a_window_opened_beside_a_running_tuner_shows_the_tuner_value_and_phase_of_every_core(
    monkeypatch, tmp_path, db, opened
):
    saved = save_machine_session(db, tmp_path, "running")
    if opened == "while a test is in flight":
        first = saved.cores[0].core
        db.insert_tuner_test(saved.session_id, this_boot(), 1, "search", "1t", "1t", first, -3, "[]", "[0]", 60.0, "{}")
    monkeypatch.setattr(tuner_tab, "running_driver", lambda: 4242)
    window = _build(monkeypatch, tmp_path, db=db)
    try:
        for _ in range(3):
            window._tuner_tab.refresh()
        cells = [window._core_grid._cells[record.core] for record in saved.cores]
        shown = [(cell._status_label.text(), cell._detail_label.text()) for cell in cells]
        assert shown == [(tuner_phase_label(record.phase), f"tuner {record.value}") for record in saved.cores]
    finally:
        window._history_db = None


@pytest.mark.req("RUN.live")
def test_the_first_session_seen_with_its_test_in_flight_leaves_no_core_testing_after_its_test_ended(
    monkeypatch, tmp_path, db
):
    window = _build(monkeypatch, tmp_path, db=db)
    try:
        monkeypatch.setattr(tuner_tab, "running_driver", lambda: 4242)
        window._tuner_tab.refresh()
        saved = save_machine_session(db, tmp_path, "running")
        first, second = (record.core for record in saved.cores)
        row = db.insert_tuner_test(
            saved.session_id, this_boot(), 1, "search", "1t", "1t", first, -3, "[]", "[0]", 60.0, "{}"
        )
        window._tuner_tab.refresh()
        db.end_tuner_test(row, "pass", 60.0, "[]", None, "{}", "", "[]", "")
        db.insert_tuner_test(
            saved.session_id, this_boot(), 2, "search", "1t", "1t", second, -2, "[]", "[1]", 60.0, "{}"
        )
        window._tuner_tab.refresh()
        states = {core: window._core_grid._cells[core]._state for core in (first, second)}
        values = [window._core_grid._cells[core]._detail_label.text() for core in (first, second)]
        assert (states, values) == ({first: "pending", second: "testing"}, ["tuner 0", "tuner 0"])
    finally:
        window._history_db = None


@pytest.mark.req("UI5.scheme")
def test_the_status_bar_has_what_was_lost_in_red_and_what_the_app_goes_on_without_in_orange(monkeypatch, tmp_path):
    from PySide6.QtWidgets import QLabel

    def broken():
        raise OSError("disk full")

    win = _build(monkeypatch, tmp_path, db_factory=broken, settings_problem="settings.json: Expecting value")
    win.show_style_fallback("system Qt style crashed in a probe (SIGSEGV)")
    said = [label for label in win.statusBar().findChildren(QLabel) if label is not win._status_msg]
    red, orange = (f"color: ${color}; font: 10px monospace;" for color in ("COLOR_FAIL", "COLOR_WARN_SOFT"))
    assert {label.text(): label.property(SHEET) for label in said} == {
        "  At start: MSR and ryzen_smu driver could not be opened": "color: $COLOR_WARN_SOFT;",
        "  Settings not read, defaults in use": red,
        "  History is off: disk full": red,
        "  system Qt style crashed in a probe (SIGSEGV): running in Fusion": orange,
    }


WINDOW_CONTROLS = {
    "Start test": "after the start checks, runs the stress test on the ticked cores and locks the other starters",
    "Stop test": "asks the running test to stop and says Stopping...",
    "Save Profile": "saves the Configuration tab's profile to the chosen file",
    "Load Profile": "shows the chosen file's profile in the Configuration tab when the form can hold it exactly",
}


def _toolbar_controls(window):
    from PySide6.QtWidgets import QAbstractButton, QToolBar

    toolbar = window.findChild(QToolBar)
    buttons = {b.text() for b in toolbar.findChildren(QAbstractButton) if b.objectName() != "qt_toolbar_ext_button"}
    actions = {a.text() for a in toolbar.actions() if a.text() and toolbar.widgetForAction(a) is None}
    return toolbar, buttons | actions


@pytest.mark.req("T23.contract.window")
def test_every_toolbar_control_of_the_window_is_listed_with_its_reaction(window):
    _, controls = _toolbar_controls(window)
    assert controls == set(WINDOW_CONTROLS)


@pytest.mark.req("T23.contract.window")
@pytest.mark.parametrize("connected", [True, False])
def test_start_test_runs_its_checks_only_through_its_connection(window, monkeypatch, no_modal, connected):
    monkeypatch.setattr(mw, "get_backend", lambda _n: MagicMock())
    for box in window._config_tab._core_boxes.values():
        box.setChecked(False)
    if not connected:
        window._start_btn.clicked.disconnect()
    window._start_btn.click()
    assert (no_modal.warning.called and no_modal.warning.call_args.args[1] == "No cores") is connected


@pytest.mark.req("T23.contract.window")
@pytest.mark.parametrize("connected", [True, False])
def test_stop_test_stops_the_run_only_through_its_connection(window, connected):
    worker = _mock_worker()
    window._worker = worker
    window._logger = MagicMock()
    window._stop_btn.setEnabled(True)
    if not connected:
        window._stop_btn.clicked.disconnect()
    window._stop_btn.click()
    assert worker.scheduler.stop.called is connected
    window._worker = None


@pytest.mark.req("T23.contract.window")
@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize("name", ["Save Profile", "Load Profile"])
def test_a_profile_action_reacts_only_through_its_connection(window, tmp_path, name, connected):
    toolbar, _ = _toolbar_controls(window)
    action = next(a for a in toolbar.actions() if a.text() == name)
    path = tmp_path / "profile.json"
    stored = window._config_tab.get_profile()
    stored.seconds_per_core = 123
    if name == "Load Profile":
        save_profile(stored, path)
    if not connected:
        action.triggered.disconnect()
    with (
        patch("corecycler.gui.main_window.QFileDialog.getSaveFileName", return_value=(str(path), "")),
        patch("corecycler.gui.main_window.QFileDialog.getOpenFileName", return_value=(str(path), "")),
    ):
        action.trigger()
    if name == "Save Profile":
        assert path.exists() is connected
    else:
        assert (window._config_tab.get_profile().seconds_per_core == 123) is connected


class TestTables:
    @pytest.mark.req("UI5.one_line")
    def test_no_table_wraps_a_long_text_into_lines_its_row_cuts_in_half(self, window):
        from PySide6.QtWidgets import QTableWidget

        tables = window.findChildren(QTableWidget)
        assert len(tables) >= 7
        assert [table.accessibleName() for table in tables if table.wordWrap()] == []

    @pytest.mark.req("UI5.one_line")
    def test_every_cell_sits_on_the_middle_of_its_row(self):
        from PySide6.QtCore import Qt

        from corecycler.gui.widgets import table_item

        for side in (Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignCenter):
            cell = Qt.AlignmentFlag(table_item("a text", side).textAlignment())
            assert cell & Qt.AlignmentFlag.AlignVertical_Mask == Qt.AlignmentFlag.AlignVCenter
            assert cell & side == side

"""MainWindow slot logic in isolation.

Constructing a real MainWindow would open/write the user's real history DB, so
its slots are exercised bound to a SimpleNamespace mock -- the pattern already
used in test_ui_consistency / test_memory_monitor. Focus: a run's end and
the mutual-exclusion handlers.
"""

from __future__ import annotations

import json
import sys as _sys
import time
import types
from types import MethodType
from unittest.mock import MagicMock

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.engine.backends.base import Outcome, StressResult
from corecycler.gui.main_window import MainWindow


def _mw(**over):
    ns = types.SimpleNamespace()
    ns._results_tab = MagicMock()
    ns._config_tab = MagicMock()
    ns._config_tab.get_profile.return_value = MagicMock(cycle_count=2)
    ns._test_start_time = time.monotonic()
    ns._start_btn = MagicMock()
    ns._stop_btn = MagicMock()
    ns._tuner_tab = MagicMock()
    ns._tuner_tab.is_running = False
    ns._memory_tab = MagicMock(_stress_worker=None)
    ns._worker = None
    ns._own_test_running = MethodType(MainWindow._own_test_running, ns)
    ns._grid_takes_the_tuner = MethodType(MainWindow._grid_takes_the_tuner, ns)
    ns._smu_tab = MagicMock()
    ns._history_tab = MagicMock()
    ns._monitor_tab = MagicMock()
    ns._core_grid = MagicMock()
    ns._core_grid._cells = {0: None, 1: None}
    ns._core_grid.holds_a_test_result.return_value = False
    ns._elapsed_timer = MagicMock()
    ns._core_status_cache = {0: MagicMock(state="passed")}
    ns._run_cores = {0, 1}
    ns._run_rounds = 2
    ns._run_round = 1
    ns._rounds_done = 0
    ns._active_test_core = 1
    ns._worker = None
    ns._status_msg = MagicMock()
    ns._core_telemetry = {}
    ns._logger = None
    ns._summarize = MethodType(MainWindow._summarize, ns)
    ns._log_what_was_said = MethodType(MainWindow._log_what_was_said, ns)
    for k, v in over.items():
        setattr(ns, k, v)
    return ns


def _call(name, ns, *args):
    return MethodType(getattr(MainWindow, name), ns)(*args)


class TestOnTestCompleted:
    @pytest.mark.req("RUN.verdict")
    @pytest.mark.parametrize(
        ("states", "retest"),
        [
            ({0: "passed", 1: "passed"}, []),
            ({0: "passed", 1: "pending", 3: "failed", 4: "unjudged"}, [3, 4]),
        ],
        ids=["all passed", "one failed, one without a verdict, one not tested"],
    )
    def test_the_cores_that_were_tested_and_did_not_pass_are_offered_for_a_retest(self, states, retest):
        ns = _mw()
        _call("_on_test_completed", ns, json.dumps(states))
        ns._config_tab.set_cores_to_retest.assert_called_with(retest)


class TestMutualExclusion:
    def test_tuner_running_locks_manual_and_memory(self):
        ns = _mw()
        _call("_on_tuner_running_changed", ns, True)
        ns._start_btn.setEnabled.assert_called_with(False)
        ns._smu_tab.set_tuner_running.assert_called_with(True)
        ns._memory_tab.set_test_running.assert_called_with(True)

    def test_tuner_stopped_releases_manual(self):
        ns = _mw()
        _call("_on_tuner_running_changed", ns, False)
        ns._start_btn.setEnabled.assert_called_with(True)
        ns._smu_tab.set_tuner_running.assert_called_with(False)

    def test_memory_stress_started_locks_starters(self):
        ns = _mw()
        _call("_on_memory_stress_started", ns)
        ns._start_btn.setEnabled.assert_called_with(False)
        ns._tuner_tab.set_test_running.assert_called_with(True)


class TestCleanup:
    def test_cleanup_resets_ui_and_clears_worker(self):
        ns = _mw(_worker=MagicMock())
        _call("_cleanup_worker", ns)
        ns._start_btn.setEnabled.assert_called_with(True)
        ns._stop_btn.setEnabled.assert_called_with(False)
        ns._tuner_tab.set_test_running.assert_called_with(False)
        ns._memory_tab.set_test_running.assert_called_with(False)
        ns._elapsed_timer.stop.assert_called_once()
        assert ns._worker is None
        assert ns._active_test_core is None


class TestGridAndCacheSlots:
    def test_core_started_tracks_active_core(self):
        ns = _mw()
        _call("_on_core_started", ns, 5, 0)
        assert ns._active_test_core == 5
        ns._monitor_tab.set_active_core.assert_called_with(5)

    def test_status_cached(self):
        ns = _mw()
        st = MagicMock()
        _call("_on_status_cached", ns, 2, st)
        assert ns._core_status_cache[2] is st

    def test_a_completed_round_is_counted(self):
        ns = _mw()
        _call("_on_cycle_cached", ns, 7)
        assert ns._rounds_done == 8

    def test_tuner_core_update_pushes_grid_status(self):
        ns = _mw()
        _call("_on_tuner_core_update", ns, 3, "testing")
        ns._core_grid.update_core_status.assert_called()

    def test_tuner_core_info_updates_grid_and_smu(self):
        ns = _mw()
        _call("_on_tuner_core_info", ns, 3, -35, "confirm")
        ns._core_grid.update_core_telemetry.assert_called()
        ns._smu_tab.read_core.assert_called_with(3)

    @pytest.mark.req("RUN.verdict", "VERDICT.42")
    @pytest.mark.parametrize(
        ("outcome", "detail", "errors", "lines"),
        [
            (Outcome.COMPUTATION, "why", [(4, "why")], []),
            (Outcome.NOT_STARTED, "why", [], [(4, "No verdict: why")]),
            (Outcome.PASS, "others took 18%", [], [(4, "others took 18%")]),
            (Outcome.PASS, "", [], []),
        ],
    )
    def test_the_log_tells_a_failure_a_test_without_a_verdict_and_the_note_of_a_pass(
        self, outcome, detail, errors, lines
    ):
        ns = _mw()
        _call("_on_core_finished", ns, 4, StressResult(core_id=4, outcome=outcome, detail=detail, duration_seconds=1.0))
        assert [call.args for call in ns._results_tab.add_error.call_args_list] == errors
        assert [call.args for call in ns._results_tab.add_log.call_args_list] == lines

"""HistoryTab context grouping, detail rendering, menus, exports and deletes.

Complements test_history_tab.py: that file covers the view-mode wiring and the
destructive-delete guards, this one drives the context table, the run and tuner
detail panes, the two context menus and every no-database refusal.
"""

from __future__ import annotations

import json
import sys as _sys
import time
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtGui import QFont, QTextDocumentFragment
from PySide6.QtWidgets import QHeaderView, QTableWidgetItem

from corecycler.engine import heavy_test_lock
from corecycler.engine.backends import get_backend, load_all
from corecycler.engine.backends.base import StressMode
from corecycler.gui import history_tab as ht
from corecycler.gui import style
from corecycler.gui.style import theme
from corecycler.gui.widgets import data_table, fit_columns
from corecycler.history.context import compute_co_hash
from corecycler.history.db import (
    CoreResultRecord,
    EventRecord,
    HistoryDB,
    RunRecord,
    TelemetrySample,
    TuningContextRecord,
)
from tests._tuner_world import UNREADABLE_ROWS, save_machine_session


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _yes():
    from PySide6.QtWidgets import QMessageBox

    return QMessageBox.StandardButton.Yes


def _no():
    from PySide6.QtWidgets import QMessageBox

    return QMessageBox.StandardButton.No


def _point():
    from PySide6.QtCore import QPoint

    return QPoint(0, 0)


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


def _tab(database=None):
    _qapp()
    return ht.HistoryTab(database)


def _tints(table, row):
    return [table.item(row, column).data(style.TINT) for column in range(table.columnCount())]


def _tips(table, row):
    return [table.item(row, column).toolTip() for column in range(table.columnCount())]


def _seed_context(db, bios, offsets, *, notes="", scalar=None, boost=None, limits=(None, None, None), co_hash=None):
    payload = json.dumps(offsets)
    return db.create_context(
        TuningContextRecord(
            bios_version=bios,
            co_offsets_json=payload,
            co_hash=co_hash or f"{bios}:{json.dumps(offsets, sort_keys=True)}",
            pbo_scalar=scalar,
            boost_limit_mhz=boost,
            ppt_limit_w=limits[0],
            tdc_limit_a=limits[1],
            edc_limit_a=limits[2],
            notes=notes,
        )
    )


def _seed_run(db, started_at, *, status="completed", cores_failed=0, unjudged=0, context_id=None):
    return db.create_run(
        RunRecord(
            started_at=started_at,
            status=status,
            backend="mprime",
            stress_mode="SSE",
            fft_preset="SMALL",
            cpu_model="Test 8C",
            seconds_per_core=600,
            cycle_count=1,
            total_cores=4,
            cores_passed=4 - cores_failed - unjudged,
            cores_failed=cores_failed,
            total_seconds=600.0,
            context_id=context_id,
            bios_version="2402",
        )
    )


class TestViewSelector:
    def _show(self, tab, mode):
        tab._view_select.setCurrentIndex(tab._view_select.findData(mode))

    def test_each_choice_selects_its_view(self, db):
        tab = _tab(db)
        for mode in (tab.VIEW_ALL, tab.VIEW_TUNER, tab.VIEW_GROUPED):
            self._show(tab, mode)
            assert tab._view_mode == mode
            assert tab._view_select.currentData() == mode
        assert not tab._context_table.isHidden()

    def test_all_view_populates_runs_table(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        _seed_run(db, "2026-07-21T10:00:00+00:00", status="crashed")
        tab = _tab(db)
        self._show(tab, tab.VIEW_ALL)
        assert tab._runs_table.rowCount() == 2
        assert tab._context_table.isHidden()
        assert tab._total_label.text() == "Stress test runs: 2"
        assert _spoken(tab._counts_label.text()).split("   ") == ["Completed: 1", "Crashed: 1"]

    def test_the_choices_read_as_words(self, db):
        tab = _tab(db)
        shown = [tab._view_select.itemText(i) for i in range(tab._view_select.count())]
        assert shown == ["Stress tests by setup", "All stress tests", "Tuning sessions"]


class TestWithoutDatabase:
    def test_refresh_is_a_noop(self):
        tab = _tab(None)
        tab.refresh()
        assert tab._runs_table.rowCount() == 0

    def test_preserving_refresh_is_a_noop(self):
        tab = _tab(None)
        tab._refresh_preserve_context()
        assert tab._contexts == []

    def test_tuner_session_load_is_empty(self):
        assert _tab(None)._load_tuner_sessions() == []

    def test_bulk_csv_export_is_a_noop(self):
        tab = _tab(None)
        with patch("corecycler.gui.history_tab.QFileDialog.getSaveFileName") as dlg:
            tab._export_bulk_csv([0])
        assert not dlg.called

    @pytest.mark.req("T22.history.off")
    def test_without_a_database_the_tab_says_history_is_off_not_zero_runs(self, db):
        assert _tab(None)._total_label.text() == "History is off: no history database is open, so nothing is shown"
        assert _tab(db)._total_label.text() == "Stress test runs: 0"

    def test_run_delete_is_a_noop(self):
        tab = _tab(None)
        with patch("corecycler.gui.history_tab.QMessageBox.question") as ask:
            tab._delete_runs([0])
        assert not ask.called

    def test_context_delete_is_a_noop(self):
        tab = _tab(None)
        with patch("corecycler.gui.history_tab.QMessageBox.question") as ask:
            tab._delete_contexts([0])
        assert not ask.called

    def test_tuner_session_delete_is_a_noop(self):
        tab = _tab(None)
        with patch("corecycler.gui.history_tab.QMessageBox.question") as ask:
            tab._delete_tuner_sessions([0])
        assert not ask.called

    def test_context_note_is_a_noop(self):
        tab = _tab(None)
        with patch("corecycler.gui.history_tab.QInputDialog.getText") as dlg:
            tab._add_context_note(TuningContextRecord(id=1))
        assert not dlg.called

    def test_context_note_without_context_id_is_a_noop(self, db):
        tab = _tab(db)
        with patch("corecycler.gui.history_tab.QInputDialog.getText") as dlg:
            tab._add_context_note(TuningContextRecord(id=None))
        assert not dlg.called

    def test_json_export_is_a_noop(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._db = None
        with patch("corecycler.gui.history_tab.QFileDialog.getSaveFileName") as dlg:
            tab._export_json(0)
        assert not dlg.called

    def test_csv_export_is_a_noop(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._db = None
        with patch("corecycler.gui.history_tab.QFileDialog.getSaveFileName") as dlg:
            tab._export_csv(0)
        assert not dlg.called

    def test_exports_refuse_an_out_of_range_row(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        with patch("corecycler.gui.history_tab.QFileDialog.getSaveFileName") as dlg:
            tab._export_json(99)
            tab._export_csv(99)
        assert not dlg.called


def _grouped_tab(db):
    tab = _tab(db)
    tab._view_mode = tab.VIEW_GROUPED
    tab.refresh()
    return tab


class TestContextTable:
    def test_bios_change_is_marked_on_the_newer_context(self, db):
        old = _seed_context(db, "2402", {"0": -20})
        new = _seed_context(db, "2403", {"0": -25})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=old)
        _seed_run(db, "2026-07-21T10:00:00+00:00", context_id=new)
        tab = _grouped_tab(db)
        assert tab._context_table.rowCount() == 2
        assert tab._context_table.item(0, 0).text() == "2403 *"
        assert tab._context_table.item(0, 0).toolTip()
        assert tab._context_table.item(1, 0).text() == "2402"
        assert not tab._context_table.item(1, 0).toolTip()

    @pytest.mark.req("T22.F19")
    @pytest.mark.parametrize(
        ("older", "newer"),
        [("", "F12"), ("F12", ""), ("F12", "F12")],
        ids=["not-recorded-before", "absent-now", "same"],
    )
    def test_no_bios_change_is_marked_beside_a_missing_or_equal_version(self, db, older, newer):
        old = _seed_context(db, older, {"0": -20})
        new = _seed_context(db, newer, {"0": -25})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=old)
        _seed_run(db, "2026-07-21T10:00:00+00:00", context_id=new)
        tab = _grouped_tab(db)
        shown = [(tab._context_table.item(row, 0).text(), tab._context_table.item(row, 0).toolTip()) for row in (0, 1)]
        assert shown == [(newer or "-", ""), (older or "-", "")]
        assert [_tints(tab._context_table, row)[0] for row in (0, 1)] == [None, None]

    @pytest.mark.req("T22.F19")
    def test_a_change_across_a_context_without_a_version_is_marked_on_the_newer_one(self, db):
        for day, version in ((20, "F12"), (21, ""), (22, "F13")):
            cid = _seed_context(db, version, {"0": -20 - day})
            _seed_run(db, f"2026-07-{day}T10:00:00+00:00", context_id=cid)
        tab = _grouped_tab(db)
        shown = [tab._context_table.item(row, 0).text() for row in (0, 1, 2)]
        assert shown == ["F13 *", "-", "F12"]
        assert [_tints(tab._context_table, row)[0] for row in (0, 1, 2)] == ["COLOR_WARN", None, None]

    def test_context_row_summarises_runs_and_scalar(self, db):
        cid = _seed_context(db, "2402", {"0": -20, "1": -20}, notes="tuned", scalar=3.0)
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        _seed_run(db, "2026-07-21T10:00:00+00:00", context_id=cid, cores_failed=1)
        tab = _grouped_tab(db)
        assert tab._context_table.item(0, 1).text() == "all -20"
        assert tab._context_table.item(0, 2).text() == "3.0"
        assert tab._context_table.item(0, 3).text() == "2"
        assert tab._context_table.item(0, 4).text() == "4/4"
        assert tab._context_table.item(0, 5).text() == "tuned"

    @pytest.mark.req("RUN.verdict")
    @pytest.mark.parametrize(
        ("status", "failed", "unjudged", "result", "told", "color", "setup"),
        [
            ("completed", 0, 0, "4P/0F", "4 passed, 0 failed", None, "COLOR_PASS"),
            ("completed", 1, 0, "3P/1F", "3 passed, 1 failed", "COLOR_FAIL", "COLOR_FAIL"),
            ("completed", 0, 1, "3P/0F/1?", "3 passed, 0 failed, 1 without a verdict", "COLOR_WARN", "COLOR_MUTED"),
            ("ended early", 1, 2, "1P/1F/2?", "1 passed, 1 failed, 2 without a verdict", "COLOR_FAIL", "COLOR_FAIL"),
            ("stopped", 1, 2, "1P/1F/2?", "1 passed, 1 failed, 2 without a verdict", "COLOR_FAIL", "COLOR_FAIL"),
            ("stopped", 0, 3, "1P/0F/3?", "1 passed, 0 failed, 3 without a verdict", "COLOR_WARN", "COLOR_MUTED"),
            ("crashed", 0, 4, "", "", None, "COLOR_MUTED"),
        ],
    )
    def test_a_run_lists_what_passed_what_failed_and_what_has_no_verdict(
        self, db, status, failed, unjudged, result, told, color, setup
    ):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(
            db,
            "2026-07-20T10:00:00+00:00",
            context_id=cid,
            status=status,
            cores_failed=failed,
            unjudged=unjudged,
        )
        tab = _grouped_tab(db)
        assert tab._runs_table.item(0, 3).text() == result
        assert _tips(tab._runs_table, 0) == ["", "", "", told, "", "", "", ""]
        tints = _tints(tab._runs_table, 0)
        assert tints.pop(5) == style.STATUS_COLORS[status]
        assert tints == ([color] * 7 if color == "COLOR_FAIL" else [None, None, None, color, None, None, None])
        assert _tints(tab._context_table, 0) == [None, None, None, None, setup, None]

    @pytest.mark.req("RUN.verdict")
    def test_a_core_failed_in_a_run_without_a_result_leaves_its_row_plain(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00", status="crashed", cores_failed=1)
        assert set(_tints(_flat_tab(db)._runs_table, 0)) == {None, style.STATUS_COLORS["crashed"]}

    @pytest.mark.req("RUN.verdict")
    @pytest.mark.parametrize(
        ("results", "best", "color"),
        [
            (((1, 1, 0),), "1/1", "COLOR_PASS"),
            (((4, 4, 0), (4, 3, 1)), "4/4", "COLOR_WARN"),
            (((4, 3, 1),), "3/4", "COLOR_FAIL"),
            (((4, 3, 0),), "3/4", "COLOR_MUTED"),
        ],
        ids=["the one core passed", "all passed once and one failed once", "one failed", "one without a verdict"],
    )
    def test_a_setup_names_its_best_run_and_is_coloured_by_all_of_them(self, db, results, best, color):
        cid = _seed_context(db, "2402", {"0": -20})
        for total, passed, failed in results:
            counted = {"total_cores": total, "cores_passed": passed, "cores_failed": failed}
            db.create_run(RunRecord(**_day(20, status="completed", context_id=cid), **counted))
        table = _grouped_tab(db)._context_table
        assert (table.item(0, 4).text(), _tints(table, 0)[4]) == (best, color)

    @pytest.mark.req("RUN.rounds")
    def test_a_run_that_ended_early_is_listed_as_that_and_never_as_completed(self, db):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid, status="ended early", cores_failed=1)
        tab = _grouped_tab(db)
        cell = tab._runs_table.item(0, 5)
        assert (cell.text(), cell.foreground().color().name()) == ("Ended early", theme.COLOR_WARN)
        assert _spoken(tab._counts_label.text()) == "Ended early: 1"
        assert tab._context_table.item(0, 4).text() == "3/4"

    @pytest.mark.req("RUN.verdict")
    @pytest.mark.parametrize("status", ["stopped", "completed"])
    def test_a_run_stored_without_its_core_count_shows_no_result(self, db, status):
        cid = _seed_context(db, "2402", {"0": -20})
        db.create_run(RunRecord(started_at="2026-07-20T10:00:00+00:00", status=status, context_id=cid))
        tab = _grouped_tab(db)
        cell = tab._runs_table.item(0, 3)
        assert (cell.text(), cell.toolTip()) == ("", "")
        assert tab._context_table.item(0, 4).foreground().color().name() == theme.COLOR_MUTED

    @pytest.mark.req("RUN.setup.shown")
    @pytest.mark.parametrize("cores_failed", [0, 1], ids=["passed", "a failure"])
    def test_a_run_whose_setup_changed_is_listed_as_that_and_is_no_result_of_its_setup(self, db, cores_failed):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid, status="setup changed", cores_failed=cores_failed)
        tab = _grouped_tab(db)
        group, run = tab._context_table, tab._runs_table
        assert [group.item(0, column).text() for column in (3, 4)] == ["1", "-"]
        assert group.item(0, 4).foreground().color().name() == theme.COLOR_MUTED
        assert [run.item(0, column).text() for column in (3, 5)] == ["", "Setup changed"]
        assert run.item(0, 5).foreground().color().name() == theme.COLOR_WARN
        assert run.columnWidth(5) >= run.fontMetrics().horizontalAdvance("Setup changed")
        assert _spoken(tab._counts_label.text()) == "Setup changed: 1"

    @pytest.mark.req("RUN.setup.shown")
    def test_every_cell_of_a_setup_but_a_changed_bios_tells_the_limits_its_columns_leave_out(self, db):
        for day, bios, boost, limits in (
            (20, "2402", None, (None, None, None)),
            (21, "2402", None, (142.0, None, 170.5)),
            (22, "2403", 5850, (200.0, 160.0, 225.0)),
        ):
            cid = _seed_context(db, bios, {"0": -day}, boost=boost, limits=limits)
            _seed_run(db, f"2026-07-{day}T10:00:00+00:00", context_id=cid)
        table = _grouped_tab(db)._context_table
        shown = [[table.item(row, column).toolTip() for column in range(6)] for row in range(3)]
        newest = "Boost limit 5850 MHz, PPT 200 W, TDC 160 A, EDC 225 A"
        assert shown == [
            ["BIOS version changed from previous context", *[newest] * 5],
            ["PPT 142 W, EDC 170.5 A"] * 6,
            [""] * 6,
        ]

    @pytest.mark.req("RUN.setup.older")
    def test_a_setup_stored_before_scalar_boost_and_shaper_counted_says_its_runs_may_differ_in_them(self, db):
        limits = (142.0, 110.0, 170.0)
        for day, identity in ((20, compute_co_hash({0: -20}, limits)), (21, "another")):
            cid = _seed_context(db, "2402", {"0": -20}, boost=5750, limits=limits, co_hash=identity)
            _seed_run(db, f"2026-07-{day}T10:00:00+00:00", context_id=cid)
        table = _grouped_tab(db)._context_table
        limits_told = "Boost limit 5750 MHz, PPT 142 W, TDC 110 A, EDC 170 A"
        not_told = "Its runs were not told apart by PBO scalar, boost limit or Curve Shaper"
        shown = [{table.item(row, column).toolTip() for column in range(6)} for row in range(2)]
        assert shown == [{limits_told}, {f"{limits_told}\n{not_told}"}]

    @pytest.mark.req("RUN.setup.shown")
    def test_runs_filed_under_no_setup_are_said_to_have_none_recorded(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        table = _grouped_tab(db)._context_table
        assert [table.item(0, column).text() for column in (1, 5)] == ["(no context)", "Setup not recorded"]
        assert _tints(table, 0) == ["COLOR_MUTED"] * 6

    def test_context_without_scalar_or_completed_runs(self, db):
        cid = _seed_context(db, "2402", {})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid, status="stopped")
        tab = _grouped_tab(db)
        assert tab._context_table.item(0, 1).text() == "not read"
        assert tab._context_table.item(0, 2).text() == "-"
        assert tab._context_table.item(0, 4).text() == "-"

    def test_selecting_a_context_shows_only_its_runs(self, db):
        one = _seed_context(db, "2402", {"0": -20})
        two = _seed_context(db, "2403", {"0": -25})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=one)
        _seed_run(db, "2026-07-21T10:00:00+00:00", context_id=two)
        _seed_run(db, "2026-07-22T10:00:00+00:00", context_id=two)
        tab = _grouped_tab(db)
        tab._context_table.selectRow(0)
        assert tab._runs_table.rowCount() == 2
        tab._context_table.selectRow(1)
        assert tab._runs_table.rowCount() == 1

    def test_clearing_the_context_selection_empties_the_runs_table(self, db):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        tab = _grouped_tab(db)
        tab._context_table.clearSelection()
        tab._on_context_selected()
        assert tab._runs_table.rowCount() == 0

    def test_refresh_restores_the_selected_context(self, db):
        one = _seed_context(db, "2402", {"0": -20})
        two = _seed_context(db, "2403", {"0": -25})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=one)
        _seed_run(db, "2026-07-21T10:00:00+00:00", context_id=one)
        _seed_run(db, "2026-07-22T10:00:00+00:00", context_id=two)
        tab = _grouped_tab(db)
        tab._context_table.selectRow(1)
        assert tab._runs_table.rowCount() == 2
        tab.refresh()
        rows = {i.row() for i in tab._context_table.selectionModel().selectedRows()}
        assert rows == {1}
        assert tab._runs_table.rowCount() == 2

    def test_degenerate_metrics_still_reserve_context_table_height(self, db):
        for bios in ("2402", "2403"):
            cid = _seed_context(db, bios, {"0": -20})
            _seed_run(db, f"2026-07-2{bios[-1]}T10:00:00+00:00", context_id=cid)
        _seed_run(db, "2026-07-25T10:00:00+00:00")
        tab = _grouped_tab(db)
        assert tab._context_table.rowCount() == 3
        tab._context_table.verticalHeader().setMinimumSectionSize(1)
        for row in range(3):
            tab._context_table.setRowHeight(row, 1)
        tab._context_table.horizontalHeader().setFixedHeight(5)
        tab._auto_size_context_table()
        assert tab._context_table.maximumHeight() >= 100


class TestNothingLeftBehind:
    @pytest.mark.req("T23.history.freed")
    def test_menus_and_the_export_dialog_are_freed_after_use(self, db, monkeypatch, tmp_path):
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication, QMenu

        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        tab = _grouped_tab(db)
        tab._context_table.selectRow(0)
        tab._runs_table.selectRow(0)

        class ClosedAtOnce(QMenu):
            def exec(self, *args):
                return None

        monkeypatch.setattr(ht, "QMenu", ClosedAtOnce)
        monkeypatch.setattr(ht._ExportOptionsDialog, "exec", lambda self: ht.QDialog.DialogCode.Rejected)
        monkeypatch.setattr(ht.QFileDialog, "getSaveFileName", lambda *a, **k: (str(tmp_path / "r.json"), ""))
        for _ in range(3):
            tab._show_context_table_menu(_point())
            tab._show_context_menu(_point())
            tab._export_json(0)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert tab.findChildren(QMenu) == []
        assert tab.findChildren(ht._ExportOptionsDialog) == []


class TestContextMenus:
    def test_context_table_menu_offers_a_note_action(self, db, monkeypatch):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        tab = _grouped_tab(db)
        menu_cls = MagicMock()
        monkeypatch.setattr(ht, "QMenu", menu_cls)
        tab._context_table.selectRow(0)
        tab._show_context_table_menu(_point())
        labels = [c.args[0] for c in menu_cls.return_value.addAction.call_args_list]
        assert labels == ["Add Note..."]
        assert menu_cls.return_value.exec.called

    def test_context_table_menu_needs_a_real_context_row(self, db, monkeypatch):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        tab = _grouped_tab(db)
        menu_cls = MagicMock()
        monkeypatch.setattr(ht, "QMenu", menu_cls)
        tab._context_table.selectRow(0)
        tab._show_context_table_menu(_point())
        assert not menu_cls.called

    def test_accepted_note_is_stored(self, db):
        cid = _seed_context(db, "2402", {"0": -20}, notes="old")
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        tab = _grouped_tab(db)
        with patch("corecycler.gui.history_tab.QInputDialog.getText", return_value=("fresh", True)):
            tab._add_context_note(tab._contexts[0])
        assert db.get_context(cid).notes == "fresh"

    def test_cancelled_note_leaves_the_context_alone(self, db):
        cid = _seed_context(db, "2402", {"0": -20}, notes="old")
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        tab = _grouped_tab(db)
        with patch("corecycler.gui.history_tab.QInputDialog.getText", return_value=("fresh", False)):
            tab._add_context_note(tab._contexts[0])
        assert db.get_context(cid).notes == "old"

    def test_runs_menu_offers_single_row_exports(self, db, monkeypatch):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        menu_cls = MagicMock()
        monkeypatch.setattr(ht, "QMenu", menu_cls)
        tab._runs_table.selectRow(0)
        tab._show_context_menu(_point())
        labels = [c.args[0] for c in menu_cls.return_value.addAction.call_args_list]
        assert labels == ["Export JSON...", "Export CSV...", "Delete"]

    def test_runs_menu_offers_multi_row_actions(self, db, monkeypatch):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        _seed_run(db, "2026-07-21T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        menu_cls = MagicMock()
        monkeypatch.setattr(ht, "QMenu", menu_cls)
        tab._runs_table.selectAll()
        tab._show_context_menu(_point())
        labels = [c.args[0] for c in menu_cls.return_value.addAction.call_args_list]
        assert labels == ["Compare", "Export All as CSV...", "Delete"]

    def test_runs_menu_is_suppressed_in_tuner_view(self, db, monkeypatch, tmp_path):
        save_machine_session(db, tmp_path, "completed")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_TUNER
        tab.refresh()
        menu_cls = MagicMock()
        monkeypatch.setattr(ht, "QMenu", menu_cls)
        tab._show_context_menu(_point())
        assert not menu_cls.called

    def test_runs_menu_needs_a_selection(self, db, monkeypatch):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._runs_table.clearSelection()
        menu_cls = MagicMock()
        monkeypatch.setattr(ht, "QMenu", menu_cls)
        tab._show_context_menu(_point())
        assert not menu_cls.called


def _seed_detailed_run(db, ctx_id=None, settings_json='{"backend": "mprime"}'):
    rid = db.create_run(
        RunRecord(
            started_at="2026-07-20T10:00:00+00:00",
            finished_at="2026-07-20T11:00:00+00:00",
            status="completed",
            backend="mprime",
            stress_mode="SSE",
            fft_preset="SMALL",
            cpu_model="Test 8C",
            seconds_per_core=600,
            cycle_count=2,
            variable_load=True,
            idle_stability_test=30.0,
            total_cores=2,
            cores_passed=1,
            cores_failed=1,
            total_seconds=1200.0,
            context_id=ctx_id,
            bios_version="2402",
            settings_json=settings_json,
        )
    )
    db.insert_core_result(
        CoreResultRecord(
            run_id=rid,
            core_id=0,
            ccd=0,
            cycle=0,
            started_at="2026-07-20T10:00:00+00:00",
            passed=True,
            elapsed_seconds=600.0,
            peak_freq_mhz=5200.0,
            max_temp_c=78.0,
            min_vcore_v=1.05,
            max_vcore_v=1.25,
        )
    )
    db.insert_core_result(
        CoreResultRecord(
            run_id=rid,
            core_id=1,
            ccd=None,
            cycle=0,
            started_at="2026-07-20T10:10:00+00:00",
            passed=False,
            elapsed_seconds=100.0,
            error_message="rounding error",
            error_type="computation",
        )
    )
    return rid


def _seed_telemetry(db, rid):
    samples = []
    for i, effective in enumerate((4900.0, 5000.0, 4975.0)):
        samples.append(
            TelemetrySample(
                run_id=rid,
                core_id=0,
                timestamp=f"2026-07-20T10:0{i}:00+00:00",
                freq_mhz=3000.0 + i * 1000.0,
                effective_max_mhz=5000.0 + i * 100.0,
                temp_c=70.0 + i,
                vcore_v=1.1 + i * 0.01,
                pm_clock_mhz=5000.0,
                pm_effective_mhz=effective,
                pm_c0_pct=100.0,
                pm_volts=1.1,
            )
        )
        samples.append(
            TelemetrySample(
                run_id=rid,
                core_id=1,
                timestamp=f"2026-07-20T10:0{i}:00+00:00",
                freq_mhz=4900.0 + i * 50.0,
                temp_c=72.0 + i,
                vcore_v=1.2 + i * 0.01,
                pm_clock_mhz=5000.0,
                pm_effective_mhz=2400.0,
                pm_c0_pct=50.0,
            )
        )
    db.insert_telemetry_block(samples)


def _run_by_id(db, rid):
    return next(r for r in db.list_runs() if r.id == rid)


class TestRunDetail:
    @pytest.mark.req("T34.telemetry", "O19.stretch")
    def test_detail_renders_context_events_and_telemetry(self, db):
        limits = (142.0, None, 170.0)
        cid = _seed_context(db, "2402", {"0": -20, "1": -25}, notes="tuned", scalar=3.0, boost=5200, limits=limits)
        rid = _seed_detailed_run(db, cid)
        db.insert_event(
            EventRecord(
                run_id=rid,
                timestamp="2026-07-20T10:05:00+00:00",
                event_type="error",
                core_id=1,
                message="boom",
            )
        )
        db.insert_event(
            EventRecord(
                run_id=rid,
                timestamp="2026-07-20T10:06:00+00:00",
                event_type="info",
                core_id=None,
                message="note",
            )
        )
        _seed_telemetry(db, rid)
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._show_run_detail(_run_by_id(db, rid))

        info = tab._detail_info.text()
        assert "variable-load" in info
        assert "idle-test=30s" in info

        text = tab._events_log.toPlainText()
        assert "Tuning Context" in text
        assert "BIOS: 2402" in text
        assert "Core 0: -20" in text
        assert "PBO Scalar: 3.0" in text
        assert "Boost Limit: 5200 MHz\n  PPT: 142 W\n  EDC: 170 A\n" in text
        assert "TDC" not in text
        assert "Notes: tuned" in text
        times = [ht.format_local(f"2026-07-20T10:0{minute}:00+00:00") for minute in (5, 6)]
        assert f"{times[0]}  boom\n{times[1]}  note\n" in text
        assert "Total samples: 6" in text
        core_0, core_1 = text.split("Telemetry Summary")[1].split("Settings Snapshot")[0].split("  Core 1: ")
        assert "Boost ceiling: 5200 MHz" in core_0
        assert "Clock stretch: peak 2.0% (median 0.5%) over 3 loaded samples" in core_0
        assert "Boost ceiling" not in core_1
        assert "stretch" not in core_1.lower()
        assert "Freq: 4900-5000 MHz" in core_1
        assert "Temp: 70.0-72.0 C" in text
        assert "Vcore: 1.1000-1.1200V" in text
        assert "Settings Snapshot" in text
        assert tab._core_results_table.item(0, 7).text() == "1.0500-1.2500V"
        assert tab._core_results_table.item(1, 1).text() == "-"

    @pytest.mark.req("RUN.events")
    def test_the_events_of_a_run_read_as_words_not_as_stored_names(self, db):
        rid = _seed_detailed_run(db)
        for kind, core, message in (
            ("program", None, "mprime 1a2b"),
            ("setup", None, "Changed while it ran: PPT 142 W -> 200 W"),
            ("core_start", 3, "Core 3 started (cycle 1)"),
            ("phase_change", 3, "Core 3 phase: late machine checks"),
            ("phase_change", 3, "Core 3 phase: stress"),
            ("error", 3, "Core 3 FAIL: wrong result"),
        ):
            db.insert_event(EventRecord(run_id=rid, event_type=kind, core_id=core, message=message))
        tab = _tab(db)
        tab._show_run_detail(_run_by_id(db, rid))
        events = tab._events_log.toPlainText().split("\u2500\u2500 Events \u2500\u2500\n")[1].splitlines()[:6]
        assert [line.split("  ", 1)[1] for line in events] == [
            "Program: mprime 1a2b",
            "Setup: Changed while it ran: PPT 142 W -> 200 W",
            "Core 3 started (cycle 1)",
            "Core 3: Log check",
            "Core 3: Stress",
            "Core 3 FAIL: wrong result",
        ]

    @pytest.mark.req("NG.checked")
    @pytest.mark.parametrize(
        ("program", "mode", "listed", "named", "compared"),
        [
            ("mprime", "AVX2", "AVX2", "mprime / AVX2 / SMALL", "mprime/AVX2"),
            ("y-cruncher", "SSE", "SSE", "y-cruncher / SSE", "y-cruncher/SSE"),
            ("stress-ng", "AVX2", "-", "stress-ng", "stress-ng"),
            ("stressapptest", "SSE", "-", "stressapptest", "stressapptest"),
            ("gone-tool", "AVX", "AVX", "gone-tool / AVX / SMALL", "gone-tool/AVX"),
        ],
    )
    def test_a_run_names_only_the_settings_its_program_has(self, db, program, mode, listed, named, compared):
        load_all()
        run = RunRecord(cpu_model="Test 8C", backend=program, stress_mode=mode, fft_preset="SMALL", status="completed")
        first, second = (db.create_run(run) for _ in range(2))
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        assert tab._runs_table.item(0, 2).text() == listed
        tab._show_run_detail(_run_by_id(db, first))
        assert tab._detail_info.text().split("  |  ")[1] == named
        tab._runs_table.selectAll()
        tab._compare_selected()
        assert f":  {compared}  " in tab._events_log.toPlainText().splitlines()[1]

    @pytest.mark.req("NG.checked")
    def test_a_program_with_two_instruction_sets_has_the_one_that_ran_named(self, db, monkeypatch):
        load_all()
        both = [StressMode.SSE, StressMode.AVX]
        monkeypatch.setattr(type(get_backend("stress-ng")), "get_supported_modes", lambda _self: both)
        db.create_run(RunRecord(backend="stress-ng", stress_mode="AVX", status="completed"))
        assert _flat_tab(db)._runs_table.item(0, 2).text() == "AVX"

    def test_unparsable_settings_are_shown_verbatim(self, db):
        rid = _seed_detailed_run(db, settings_json="not json at all")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._show_run_detail(_run_by_id(db, rid))
        assert "not json at all" in tab._events_log.toPlainText()

    def test_degenerate_metrics_still_reserve_result_table_height(self, db):
        rid = _seed_detailed_run(db)
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._show_run_detail(_run_by_id(db, rid))
        assert tab._core_results_table.rowCount() == 2
        tab._core_results_table.verticalHeader().setMinimumSectionSize(1)
        for row in range(2):
            tab._core_results_table.setRowHeight(row, 1)
        tab._core_results_table.horizontalHeader().setFixedHeight(5)
        tab._auto_size_core_results_table(ends_in_text=True)
        assert tab._core_results_table.maximumHeight() >= 80

    def test_expanding_an_open_detail_keeps_the_manual_split(self, db):
        rid = _seed_detailed_run(db)
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab.show()
        tab._show_run_detail(_run_by_id(db, rid))
        assert tab._detail_widget.isVisible()
        tab._splitter.setSizes([90, 310])
        before = tab._splitter.sizes()
        tab._expand_detail()
        assert tab._splitter.sizes() == before
        tab.hide()


class TestMachineSessionDetail:
    def test_rows_are_skipped_without_a_database(self, db, tmp_path):
        save_machine_session(db, tmp_path, "completed")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_TUNER
        tab.refresh()
        tab._db = None
        tab._runs_table.clearContents()
        tab._populate_tuner_sessions()
        assert tab._runs_table.rowCount() == 1
        assert tab._runs_table.item(0, 0) is None


class TestLoadCoProfile:
    def test_without_a_selected_session_nothing_is_emitted(self, db):
        tab = _tab(db)
        tab._selected_tuner_session = None
        emitted = []
        tab.load_profile_requested.connect(emitted.append)
        tab._on_load_co_profile()
        assert emitted == []


@pytest.mark.req("T23.history.uncapped")
def test_every_run_session_and_setup_is_listed_and_counted_past_the_old_caps(db, tmp_path):
    setup = _seed_context(db, "2402", {"0": -20})
    for second in range(501):
        _seed_run(db, f"2026-07-20T10:{second // 60:02d}:{second % 60:02d}+00:00", context_id=setup)
    for number in range(100):
        _seed_context(db, f"b{number}", {"0": -number})
    for number in range(1, 103):
        save_machine_session(db, tmp_path, "completed", session_id=number)
    tab = _grouped_tab(db)
    assert (tab._context_table.rowCount(), tab._context_table.item(100, 3).text()) == (101, "501")
    with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_no()) as ask:
        tab._delete_contexts([100])
    assert "ALL 501 associated test run(s)" in ask.call_args.args[2]
    tab._view_mode = tab.VIEW_ALL
    tab.refresh()
    assert tab._runs_table.rowCount() == 501
    tab._view_mode = tab.VIEW_TUNER
    tab.refresh()
    assert tab._runs_table.rowCount() == 102


class TestDeleteSelected:
    def test_tuner_view_deletes_the_selected_session(self, db, tmp_path):
        save_machine_session(db, tmp_path, "completed")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_TUNER
        tab.refresh()
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()):
            tab._delete_selected()
        assert db.list_machine_sessions() == []

    def test_declined_session_delete_keeps_it(self, db, tmp_path):
        save_machine_session(db, tmp_path, "completed")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_TUNER
        tab.refresh()
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_no()):
            tab._delete_selected()
        assert len(db.list_machine_sessions()) == 1

    def test_grouped_view_deletes_the_selected_context_and_its_runs(self, db):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        _seed_run(db, "2026-07-21T10:00:00+00:00", context_id=cid)
        tab = _grouped_tab(db)
        tab._context_table.selectRow(0)
        tab._runs_table.clearSelection()
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()) as ask:
            tab._delete_selected()
        assert "2 associated test run(s)" in ask.call_args.args[2]
        assert db.list_contexts() == []
        assert db.list_runs() == []

    @pytest.mark.req("T23.history.delete")
    def test_a_setup_holding_tuner_sessions_is_refused_naming_them_and_nothing_is_asked_or_deleted(self, db, tmp_path):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        saved = save_machine_session(db, tmp_path, "running")
        db._execute_raw("UPDATE tuner_sessions SET context_id=? WHERE id=?", (cid, saved.session_id))
        tab = _grouped_tab(db)
        tab._context_table.selectRow(0)
        tab._runs_table.clearSelection()
        with (
            patch("corecycler.gui.history_tab.QMessageBox.question") as ask,
            patch("corecycler.gui.history_tab.QMessageBox.warning") as warn,
        ):
            tab._delete_selected()
        assert not ask.called
        assert warn.call_args.args[1:] == (
            "Setup Holds Tuner Sessions",
            f"This setup holds tuning sessions {saved.session_id}: delete those under Tuning sessions first.",
        )
        assert (len(db.list_contexts()), len(db.list_runs()), len(db.list_machine_sessions())) == (1, 1, 1)

    def test_declined_context_delete_keeps_everything(self, db):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        tab = _grouped_tab(db)
        tab._context_table.selectRow(0)
        tab._runs_table.clearSelection()
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_no()):
            tab._delete_selected()
        assert len(db.list_contexts()) == 1

    @pytest.mark.parametrize("row", [1, 99], ids=["the runs that recorded none", "none at all"])
    def test_context_delete_refuses_a_row_that_is_no_setup(self, db, row):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        _seed_run(db, "2026-07-21T10:00:00+00:00")
        tab = _grouped_tab(db)
        with patch("corecycler.gui.history_tab.QMessageBox.question") as ask:
            tab._delete_contexts([row])
        assert not ask.called
        assert len(db.list_contexts()) == 1

    @pytest.mark.parametrize("row", [1, 99])
    def test_session_delete_refuses_a_row_that_is_no_session(self, db, tmp_path, row):
        save_machine_session(db, tmp_path, "completed")
        with patch("corecycler.gui.history_tab.QMessageBox.question") as ask:
            _sessions_tab(db)._delete_tuner_sessions([row])
        assert not ask.called

    @pytest.mark.req("T23.history.delete")
    def test_while_the_tuner_runs_only_its_own_session_is_refused_and_named_as_active(self, db, tmp_path, monkeypatch):
        for number, status in ((1, "completed"), (2, "running"), (3, "completed")):
            save_machine_session(db, tmp_path, status, session_id=number)
        db.link_session(3, 2, "continue")
        monkeypatch.setattr(ht, "running_driver", lambda: 4242)
        tab = _sessions_tab(db)
        with (
            patch("corecycler.gui.history_tab.QMessageBox.warning") as warn,
            patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()) as ask,
        ):
            tab._delete_tuner_sessions([1, 2])
        assert [told.args[1] for told in warn.call_args_list] == ["Session Active"]
        assert "tuner session(s) 1 and all" in ask.call_args.args[2]
        assert sorted(session.id for session in db.list_machine_sessions()) == [2, 3]

    @pytest.mark.req("T22.history.unjudged")
    @pytest.mark.parametrize(("status", "shown"), [("running", "..."), ("crashed", "no verdict")])
    def test_a_core_without_a_verdict_reads_running_only_while_its_run_runs(self, db, status, shown):
        rid = _seed_run(db, "2026-07-20T10:00:00+00:00", status=status)
        db.insert_core_result(
            CoreResultRecord(run_id=rid, core_id=0, ccd=0, cycle=0, started_at="2026-07-20T10:00:00+00:00", passed=None)
        )
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._show_run_detail(_run_by_id(db, rid))
        assert tab._core_results_table.item(0, 3).text() == shown

    def test_flat_view_deletes_the_selected_run(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._runs_table.selectRow(0)
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()):
            tab._delete_selected()
        assert db.list_runs() == []

    def test_run_delete_refuses_an_out_of_range_row(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        with patch("corecycler.gui.history_tab.QMessageBox.question") as ask:
            tab._delete_runs([99])
        assert not ask.called
        assert len(db.list_runs()) == 1

    def test_declined_tuner_session_delete_keeps_it(self, db, tmp_path):
        save_machine_session(db, tmp_path, "completed")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_TUNER
        tab.refresh()
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_no()):
            tab._delete_tuner_sessions([0])
        assert len(db.list_machine_sessions()) == 1


class TestCompare:
    def test_comparison_needs_two_runs(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._runs_table.selectRow(0)
        tab._compare_selected()
        assert "Comparing" not in tab._detail_info.text()

    def test_rows_beyond_the_displayed_list_are_skipped(self, db):
        _seed_run(db, "2026-07-20T10:00:00+00:00")
        _seed_run(db, "2026-07-21T10:00:00+00:00")
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._runs_table.selectAll()
        tab._displayed_runs = []
        tab._compare_selected()
        assert "Comparing" not in tab._detail_info.text()

    def test_a_core_missing_from_one_run_reads_as_absent(self, db):
        first = _seed_detailed_run(db)
        second = db.create_run(
            RunRecord(
                started_at="2026-07-21T10:00:00+00:00",
                status="completed",
                backend="mprime",
                stress_mode="SSE",
                cpu_model="Test 8C",
                total_cores=1,
                cores_passed=1,
                total_seconds=600.0,
            )
        )
        db.insert_core_result(
            CoreResultRecord(
                run_id=second,
                core_id=0,
                cycle=0,
                started_at="2026-07-21T10:00:00+00:00",
                passed=True,
                elapsed_seconds=600.0,
            )
        )
        assert first != second
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._runs_table.selectAll()
        tab._compare_selected()
        assert "Comparing 2 runs across 2 cores" in tab._detail_info.text()
        order = [r.id for r in tab._displayed_runs]
        both = 1 + order.index(first) * 2
        one = 1 + order.index(second) * 2
        assert tab._core_results_table.item(1, both).text() == "FAIL"
        assert tab._core_results_table.item(1, one).text() == "-"
        assert tab._core_results_table.item(1, one + 1).text() == "-"
        assert "Run Comparison" in tab._events_log.toPlainText()

    @pytest.mark.req("RUN.verdict")
    @pytest.mark.parametrize(
        ("status", "listed", "compared"),
        [
            ("completed", "1P/1F/2?", "1P/1F/2?"),
            ("ended early", "1P/1F/2?", "1P/1F/2?"),
            ("stopped", "1P/1F/2?", "1P/1F/2?"),
            ("setup changed", "", "Setup changed"),
            ("crashed", "", "Crashed"),
            ("running", "", "Running"),
        ],
    )
    def test_a_comparison_says_of_a_run_what_the_list_says(self, db, status, listed, compared):
        for day in (20, 21):
            run = _seed_run(db, f"2026-07-{day}T10:00:00+00:00", status=status, cores_failed=1, unjudged=2)
            db.insert_core_result(CoreResultRecord(run_id=run, core_id=0, passed=True))
            db.insert_core_result(CoreResultRecord(run_id=run, core_id=1, passed=False))
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._runs_table.selectAll()
        tab._compare_selected()
        assert [tab._runs_table.item(row, 3).text() for row in range(2)] == [listed, listed]
        lines = tab._events_log.toPlainText().splitlines()[1:]
        assert [line.split("  ")[3] for line in lines] == [compared, compared]

    @pytest.mark.req("RUN.verdict")
    def test_a_core_is_compared_over_all_its_rounds(self, db):
        rounds = {0: (True, True), 1: (True, False), 2: (True, None), 3: (None, False)}
        for day in (20, 21):
            run = _seed_run(db, f"2026-07-{day}T10:00:00+00:00", cores_failed=2, unjudged=1)
            ended = f"2026-07-{day}T11:00:00+00:00"
            for core, said in rounds.items():
                for cycle, passed in enumerate(said):
                    row = CoreResultRecord(run_id=run, core_id=core, cycle=cycle, passed=passed, finished_at=ended)
                    row.elapsed_seconds = 60.0
                    db.insert_core_result(row)
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._runs_table.selectAll()
        tab._compare_selected()
        table = tab._core_results_table
        assert [table.item(core, 1).text() for core in rounds] == ["PASS", "FAIL", "no verdict", "FAIL"]
        shown = [table.item(core, 1).foreground().color().name() for core in rounds]
        assert shown == [theme.COLOR_PASS, theme.COLOR_FAIL, theme.COLOR_WARN, theme.COLOR_FAIL]
        assert table.item(0, 2).text() == "2m 00s"
        assert ["1P/2F/1?" in line for line in tab._events_log.toPlainText().splitlines()[1:]] == [True, True]

    @pytest.mark.req("RUN.verdict")
    def test_a_round_cut_by_a_stop_takes_nothing_from_the_rounds_before_it(self, db):
        for day in (20, 21):
            run = _seed_run(db, f"2026-07-{day}T10:00:00+00:00", status="stopped")
            db.insert_core_result(CoreResultRecord(run_id=run, core_id=0, cycle=0, passed=True))
            db.insert_core_result(CoreResultRecord(run_id=run, core_id=0, cycle=1))
            db.insert_core_result(CoreResultRecord(run_id=run, core_id=1, cycle=0))
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._runs_table.selectAll()
        tab._compare_selected()
        assert [tab._core_results_table.item(core, 1).text() for core in (0, 1)] == ["PASS", "no verdict"]

    @pytest.mark.req("RUN.verdict")
    def test_a_running_run_tells_the_core_under_test_from_one_that_got_no_verdict(self, db):
        run = _seed_run(db, "2026-07-20T10:00:00+00:00", status="running")
        ended = "2026-07-20T10:10:00+00:00"
        db.insert_core_result(CoreResultRecord(run_id=run, core_id=0, passed=None, finished_at=ended))
        db.insert_core_result(CoreResultRecord(run_id=run, core_id=1, passed=None))
        tab = _tab(db)
        tab._show_run_detail(db.get_run(run))
        cells = [tab._core_results_table.item(row, 3) for row in (0, 1)]
        assert [cell.text() for cell in cells] == ["no verdict", "..."]
        shown = [cell.foreground().color().name() for cell in cells]
        assert shown == [theme.COLOR_WARN, theme.COLOR_ACTIVE]

    @pytest.mark.req("RUN.setup.shown")
    def test_a_run_whose_setup_changed_is_compared_as_that_and_with_no_result(self, db):
        for day, status in ((20, "completed"), (21, "setup changed")):
            run = _seed_run(db, f"2026-07-{day}T10:00:00+00:00", status=status)
            db.insert_core_result(CoreResultRecord(run_id=run, core_id=0, passed=True, elapsed_seconds=60.0))
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._runs_table.selectAll()
        tab._compare_selected()
        table, changed = tab._core_results_table, [run.status for run in tab._displayed_runs].index("setup changed")
        headers = [table.horizontalHeaderItem(1 + 2 * run).text().split("\n")[-1] for run in range(2)]
        colors = [table.item(0, 1 + 2 * run).foreground().color().name() for run in range(2)]
        lines = tab._events_log.toPlainText().splitlines()[1:]
        assert (headers[changed], headers[1 - changed]) == ("Setup changed", "Result")
        assert (colors[changed], colors[1 - changed]) == (theme.COLOR_MUTED, theme.COLOR_PASS)
        assert ["Setup changed" in line for line in lines] == [run == changed for run in range(2)]
        assert ["4P/0F" in line for line in lines] == [run != changed for run in range(2)]

    @pytest.mark.req("RUN.verdict")
    def test_only_a_failed_core_s_whole_row_is_red_and_its_error_can_be_read_in_full(self, db):
        run = _seed_run(db, "2026-07-20T10:00:00+00:00", cores_failed=1)
        for core, passed, error in ((0, True, None), (1, False, "FATAL ERROR: Rounding was 0.5")):
            db.insert_core_result(CoreResultRecord(run_id=run, core_id=core, passed=passed, error_message=error))
        tab = _tab(db)
        tab._show_run_detail(db.get_run(run))
        table = tab._core_results_table
        assert _tints(table, 0) == [None, None, None, "COLOR_PASS", None, None, None, None, None]
        assert _tints(table, 1) == ["COLOR_FAIL"] * 9
        assert [_tips(table, row) for row in (0, 1)] == [[""] * 9, [*[""] * 8, "FATAL ERROR: Rounding was 0.5"]]

    @pytest.mark.req("RUN.setup.shown")
    @pytest.mark.parametrize(
        ("status", "first", "color"),
        [("setup changed", "Setup changed", "COLOR_MUTED"), ("completed", "Test 8C", "COLOR_PASS")],
    )
    def test_the_detail_of_a_run_whose_setup_changed_says_so_first_and_judges_no_core(self, db, status, first, color):
        run = _seed_run(db, "2026-07-20T10:00:00+00:00", status=status)
        db.insert_core_result(CoreResultRecord(run_id=run, core_id=0, passed=True, elapsed_seconds=60.0))
        tab = _tab(db)
        tab._show_run_detail(db.get_run(run))
        assert tab._detail_info.text().split("  |  ")[0] == first
        cell = tab._core_results_table.item(0, 3)
        assert (cell.text(), cell.foreground().color().name()) == ("PASS", getattr(theme, color))


class TestHelpers:
    def test_co_summary_rejects_unparsable_json(self):
        assert ht._co_summary("not json") == "unreadable"

    def test_co_summary_rejects_a_missing_value(self):
        assert ht._co_summary(None) == "unreadable"

    @pytest.mark.req("T22.history.co")
    def test_co_summary_of_an_empty_map_is_no_value_and_not_none(self):
        assert ht._co_summary("{}") == "not read"

    def test_co_summary_collapses_a_uniform_profile(self):
        assert ht._co_summary('{"0": -20, "1": -20}') == "all -20"

    def test_co_summary_spans_a_mixed_profile(self):
        assert ht._co_summary('{"0": -20, "1": -30, "2": -25}') == "mixed [-30..-20]"

    def test_best_result_without_completed_runs(self):
        runs = [
            RunRecord(status="stopped", total_cores=4, cores_passed=4),
            RunRecord(status="completed", total_cores=0),
        ]
        assert ht._best_result(runs) == "-"

    def test_best_result_picks_the_highest_pass_rate(self):
        runs = [
            RunRecord(status="completed", total_cores=16, cores_passed=8),
            RunRecord(status="completed", total_cores=4, cores_passed=3),
            RunRecord(status="completed", total_cores=4, cores_passed=2),
        ]
        assert ht._best_result(runs) == "3/4"

    def test_a_full_pass_of_every_core_is_better_than_one_of_a_single_core(self):
        runs = [RunRecord(status="completed", total_cores=cores, cores_passed=cores) for cores in (1, 16, 2)]
        assert ht._best_result(runs) == "16/16"


class TestMalformedContextData:
    """A stored CO profile is DB content: a hand-edited row or a database merged
    from elsewhere can hold anything, and a display slot must never raise."""

    @pytest.mark.req("T22.history.co")
    def test_a_non_object_profile_reads_as_unreadable_never_as_none(self):
        assert ht._co_summary("[1, 2, 3]") == "unreadable"
        assert ht._co_summary('"abc"') == "unreadable"
        assert ht._co_summary("5") == "unreadable"

    def test_mixed_value_types_still_summarise(self):
        assert ht._co_summary('{"0": -20, "1": "x"}') == "mixed"

    def test_a_malformed_profile_does_not_break_the_context_table(self, db):
        cid = db.create_context(TuningContextRecord(bios_version="2402", co_offsets_json="[1, 2, 3]", co_hash="broken"))
        _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
        tab = _grouped_tab(db)
        assert tab._context_table.rowCount() == 1
        assert tab._context_table.item(0, 1).text() == "unreadable"

    def test_non_numeric_core_ids_still_render_in_the_detail(self, db):
        cid = db.create_context(
            TuningContextRecord(
                bios_version="2402",
                co_offsets_json='{"a": -20, "b": -25}',
                co_hash="letters",
            )
        )
        rid = _seed_detailed_run(db, cid)
        tab = _tab(db)
        tab._view_mode = tab.VIEW_ALL
        tab.refresh()
        tab._show_run_detail(_run_by_id(db, rid))
        text = tab._events_log.toPlainText()
        assert "Core a: -20" in text
        assert "Core b: -25" in text

    @settings(deadline=None, max_examples=250)
    @given(st.text())
    def test_no_stored_text_can_break_the_summary(self, payload):
        assert isinstance(ht._co_summary(payload), str)

    @settings(deadline=None, max_examples=250)
    @given(
        st.recursive(
            st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(),
            lambda children: st.lists(children) | st.dictionaries(st.text(), children),
            max_leaves=8,
        )
    )
    def test_no_stored_json_value_can_break_the_summary(self, value):
        assert isinstance(ht._co_summary(json.dumps(value)), str)


@pytest.mark.req("T22.F25")
def test_the_counts_name_every_status_read_in_the_label_order_with_its_colour():
    from collections import Counter

    shown = ht.counts_html(Counter({"stopped": 2, "new-status": 1, "completed": 3, "paused": 0}))
    assert _spoken(shown).split("   ") == ["Completed: 3", "Stopped: 2", "new-status: 1"]
    assert 'color: $COLOR_PASS;">Completed:' in shown
    assert 'color: $COLOR_MUTED;">new-status:' in shown
    assert ht.counts_html(Counter()) == ""


def _spoken(html: str) -> str:
    return QTextDocumentFragment.fromHtml(html).toPlainText()


def _records(tab):
    return tab._tuner_sessions if tab._view_mode == tab.VIEW_TUNER else tab._displayed_runs


def _selected(tab):
    return [_records(tab)[row].id for row in tab._selected_run_rows()]


def _choose(tab, *ids):
    tab._runs_table.clearSelection()
    _choose_too(tab, *ids)
    assert sorted(_selected(tab)) == sorted(ids)


def _choose_too(tab, *ids):
    for row, listed in enumerate(_listed(tab)):
        if listed in ids:
            index = tab._runs_table.model().index(row, 0)
            flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
            tab._runs_table.selectionModel().select(index, flags)


def _listed(tab):
    rows = [tab._runs_table.item(row, 0).data(Qt.ItemDataRole.UserRole) for row in range(tab._runs_table.rowCount())]
    return [_records(tab)[row].id for row in rows]


def _modes(table):
    return [table.horizontalHeader().sectionResizeMode(column) for column in range(table.columnCount())]


def _sessions_tab(db):
    tab = _tab(db)
    tab._view_mode = tab.VIEW_TUNER
    tab.refresh()
    return tab


def _day(day, **fields):
    return {"started_at": f"2026-07-{day}T10:00:00+00:00", **fields}


class TestWhatStaysSelected:
    @pytest.mark.req("T23.history.kept")
    @pytest.mark.parametrize("grouped", [True, False])
    @pytest.mark.parametrize("chosen", [(1,), (1, 2)])
    def test_a_run_added_to_the_list_leaves_the_chosen_ones_chosen_and_delete_takes_those(self, db, grouped, chosen):
        cid = _seed_context(db, "2402", {"0": -20})
        for day in (20, 21, 22):
            _seed_run(db, **_day(day, context_id=cid))
        tab = _grouped_tab(db) if grouped else _flat_tab(db)
        _choose(tab, *chosen)
        _seed_run(db, **_day(23, context_id=cid))
        tab.refresh()
        assert (_listed(tab), sorted(_selected(tab))) == ([4, 3, 2, 1], [*chosen])
        assert (tab._delete_btn.isEnabled(), tab._compare_btn.isEnabled()) == (True, len(chosen) == 2)
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()):
            tab._delete_btn.click()
        assert {run.id for run in db.list_runs()} == {1, 2, 3, 4} - {*chosen}

    @pytest.mark.req("T23.history.kept")
    def test_a_session_added_to_the_list_leaves_the_chosen_one_chosen_with_its_detail(self, db, tmp_path):
        for number in (1, 2):
            save_machine_session(db, tmp_path, "completed", session_id=number)
        tab = _sessions_tab(db)
        assert _selected(tab) == [2]
        _choose(tab, 1)
        save_machine_session(db, tmp_path, "completed", session_id=3)
        tab.refresh()
        assert (_listed(tab), _selected(tab), tab._selected_tuner_session.id) == ([3, 2, 1], [1], 1)
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()):
            tab._delete_btn.click()
        assert [session.id for session in db.list_machine_sessions()] == [3, 2]
        assert (_selected(tab), tab._selected_tuner_session.id) == ([3], 3)

    @pytest.mark.req("T23.history.kept")
    def test_a_list_sorted_by_hand_keeps_its_order_and_its_choice(self, db):
        for day, cores_failed in ((20, 2), (21, 0), (22, 1)):
            _seed_run(db, **_day(day, cores_failed=cores_failed))
        tab = _flat_tab(db)
        tab._runs_table.sortItems(0, Qt.SortOrder.AscendingOrder)
        _choose(tab, 2)
        _seed_run(db, **_day(19))
        tab.refresh()
        assert (_listed(tab), _selected(tab)) == ([4, 1, 2, 3], [2])
        assert tab._runs_table.currentColumn() == 0

    @pytest.mark.req("T23.history.kept")
    def test_the_detail_its_split_and_the_place_in_its_log_stay_as_they_were(self, db, tmp_path):
        saved = save_machine_session(db, tmp_path, "completed")
        for number in range(300):
            db.insert_tuner_event(saved.session_id, f"event {number}", "boot", "info")
        run = _seed_run(db, **_day(20))
        for number in range(300):
            db.insert_event(EventRecord(run_id=run, event_type="info", message=f"line {number}"))
        tab = _flat_tab(db)
        tab.resize(900, 700)
        tab.show()
        _choose(tab, run)
        tab._splitter.setSizes([200, 420])
        split = tab._splitter.sizes()
        tab._events_log.verticalScrollBar().setValue(120)
        _seed_run(db, **_day(21))
        db.insert_event(EventRecord(run_id=run, event_type="info", message="line 300"))
        tab.refresh()
        assert (_selected(tab), tab._splitter.sizes()) == ([run], split)
        assert tab._events_log.verticalScrollBar().value() == 120
        assert tab._events_log.toPlainText().count("line ") == 301
        _choose(tab, 2)
        assert tab._events_log.verticalScrollBar().value() == 0
        _choose(tab, run)
        tab._events_log.verticalScrollBar().setValue(120)
        tab._view_select.setCurrentIndex(tab._view_select.findData(tab.VIEW_TUNER))
        bar = tab._events_log.verticalScrollBar()
        assert (bar.maximum() > 120, bar.value()) == (True, 0)
        tab.hide()

    @pytest.mark.req("T23.history.kept")
    def test_the_session_shown_in_place_of_one_that_is_gone_starts_at_the_top_of_its_log(self, db, tmp_path):
        for session_id in (1, 2):
            save_machine_session(db, tmp_path, "completed", session_id=session_id)
            for number in range(300):
                db.insert_tuner_event(session_id, f"event {number}", "boot", "info")
        tab = _sessions_tab(db)
        tab.resize(900, 700)
        tab.show()
        bar = tab._events_log.verticalScrollBar()
        bar.setValue(120)
        db.delete_tuner_session(2)
        tab.refresh()
        assert (_selected(tab), bar.maximum() > 120, bar.value()) == ([1], True, 0)
        tab.hide()

    @pytest.mark.req("T23.history.kept")
    def test_what_is_gone_closes_its_detail_and_leaves_nothing_chosen(self, db):
        for day in (20, 21):
            _seed_run(db, **_day(day))
        tab = _flat_tab(db)
        _choose(tab, 1)
        db.delete_run(1)
        tab.refresh()
        assert (_listed(tab), _selected(tab), tab._detail_widget.isHidden()) == ([2], [], True)
        assert not tab._delete_btn.isEnabled()

    @pytest.mark.req("T23.history.kept")
    def test_the_runs_that_recorded_no_setup_stay_the_chosen_setup(self, db):
        _seed_run(db, **_day(20))
        _seed_run(db, **_day(21, context_id=_seed_context(db, "2402", {"0": -20})))
        tab = _grouped_tab(db)
        tab._context_table.selectRow(1)
        _choose(tab, 1)
        _seed_run(db, **_day(22, context_id=_seed_context(db, "2403", {"0": -25})))
        tab.refresh()
        assert [index.row() for index in tab._context_table.selectionModel().selectedRows()] == [2]
        assert (_listed(tab), _selected(tab)) == ([1], [1])

    @pytest.mark.req("T23.history.kept", "T23.history.delete")
    def test_another_setup_starts_with_no_run_chosen_and_delete_then_means_the_setup(self, db):
        for day, bios in ((20, "2402"), (21, "2403")):
            _seed_run(db, **_day(day, context_id=_seed_context(db, bios, {"0": -20})))
        _seed_run(db, **_day(22))
        tab = _grouped_tab(db)
        _choose(tab, 2)
        tab._context_table.selectRow(1)
        assert (_listed(tab), _selected(tab), tab._detail_widget.isHidden()) == ([1], [], True)
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()) as ask:
            tab._delete_btn.click()
        assert "1 context(s) and ALL 1 associated test run(s)" in ask.call_args.args[2]
        assert [run.id for run in db.list_runs()] == [3, 2]
        tab._context_table.selectRow(1)
        assert (_listed(tab), tab._delete_btn.isEnabled()) == ([3], False)

    @pytest.mark.req("T23.history.kept")
    def test_another_view_starts_with_nothing_of_the_choice_before_it(self, db, tmp_path):
        cid = _seed_context(db, "2402", {"0": -20})
        for day in (20, 21):
            _seed_run(db, **_day(day, context_id=cid))
        for number in (1, 2):
            save_machine_session(db, tmp_path, "completed", session_id=number)
        tab = _tab(db)
        for other in ("all", "tuner", "grouped", "tuner", "all", "grouped", "all"):
            tab._view_select.setCurrentIndex(tab._view_select.findData(other))
            shown = _selected(tab), tab._detail_widget.isHidden(), tab._delete_btn.isEnabled()
            assert shown == {"tuner": ([2], False, True), "grouped": ([], True, True), "all": ([], True, False)}[other]
            _choose(tab, 1)

    @pytest.mark.req("T23.history.kept")
    @pytest.mark.parametrize(
        ("chosen", "entry", "done"),
        [
            ((1,), "Export JSON...", [("export_run_json_file", 1)]),
            ((1,), "Export CSV...", [("export_run_csv_file", 1)]),
            ((1,), "Delete", [2, 3]),
            ((1, 2), "Compare", 2),
            ((1, 2), "Export All as CSV...", [("export_runs_bulk_csv_file", [2, 1])]),
            ((1, 2), "Delete", [3]),
        ],
    )
    def test_a_menu_entry_acts_on_what_was_chosen_though_a_run_ended_while_the_menu_was_open(
        self, db, tmp_path, monkeypatch, chosen, entry, done
    ):
        for day in (20, 21):
            _seed_run(db, **_day(day))
        tab = _flat_tab(db)
        _choose(tab, *chosen)

        class Menu:
            def __init__(self, _parent):
                self.entries = {}

            def addAction(self, label, act):
                self.entries[label] = act

            def addSeparator(self):
                pass

            def exec(self, _place):
                _seed_run(db, **_day(22))
                tab.refresh()
                self.entries[entry]()

            def deleteLater(self):
                pass

        written = []
        monkeypatch.setattr(ht, "QMenu", Menu)
        monkeypatch.setattr(
            tab, "_write_export", lambda write, runs, _path, **_asked: written.append((write.__name__, runs))
        )
        monkeypatch.setattr(ht.QFileDialog, "getSaveFileName", lambda *_asked: (str(tmp_path / "out"), ""))
        monkeypatch.setattr(ht._ExportOptionsDialog, "exec", lambda _self: ht.QDialog.DialogCode.Accepted)
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()):
            tab._show_context_menu(_point())
        if entry == "Delete":
            assert sorted(run.id for run in db.list_runs()) == done
        elif entry == "Compare":
            assert f"Comparing {done} runs" in tab._detail_info.text()
        else:
            assert written == done


class TestReadAgain:
    @pytest.mark.req("T23.history.fresh")
    def test_history_is_read_again_each_time_its_tab_is_opened(self, db):
        tab = _flat_tab(db)
        tab.show()
        tab.hide()
        _seed_run(db, **_day(20))
        assert _listed(tab) == []
        tab.show()
        assert (_listed(tab), tab._total_label.text()) == ([1], "Stress test runs: 1")
        tab.hide()

    @pytest.mark.req("T23.history.quick")
    def test_a_run_of_many_rounds_opens_at_once_after_one_with_as_many(self, db):
        for day in (20, 21):
            run = _seed_run(db, **_day(day))
            for number in range(160):
                db.insert_core_result(
                    CoreResultRecord(run_id=run, core_id=number % 16, cycle=number // 16, passed=True)
                )
        tab = _flat_tab(db)
        tab.resize(1000, 700)
        tab.show()
        tab._runs_table.selectRow(1)
        _qapp().processEvents()
        begun = time.process_time()
        tab._runs_table.selectRow(0)
        assert time.process_time() - begun < 1.0
        assert tab._core_results_table.rowCount() == 160
        tab.hide()

    @pytest.mark.req("T23.history.quick")
    def test_a_column_is_as_wide_as_what_it_says_and_is_measured_once_for_all_rows(self, db):
        db.insert_core_result(CoreResultRecord(run_id=_seed_run(db, **_day(20)), core_id=0, passed=False))
        long = "a hardware error that names what went wrong at some length" * 2
        db.insert_core_result(
            CoreResultRecord(run_id=_seed_run(db, **_day(21, status="setup changed")), core_id=0, error_message=long)
        )
        tab = _flat_tab(db)
        runs, cores = tab._runs_table, tab._core_results_table
        runs.setFont(QFont("monospace", 30))
        tab.resize(1000, 700)
        tab.show()
        _choose(tab, 1, 2)
        tab._compare_selected()
        assert {*_modes(cores)} == {QHeaderView.ResizeMode.Stretch}
        _choose(tab, 2)
        assert {*_modes(cores)} == {QHeaderView.ResizeMode.Interactive}
        tab.resize(1200, 700)
        _qapp().processEvents()
        error = cores.columnCount() - 1
        assert cores.columnWidth(error) >= cores.fontMetrics().horizontalAdvance(long)
        assert cores.columnWidth(0) < cores.columnWidth(error)
        _choose(tab, 1)
        _qapp().processEvents()
        assert cores.horizontalHeader().length() == cores.viewport().width()
        for table in (runs, cores):
            assert QHeaderView.ResizeMode.ResizeToContents not in _modes(table)
        tab.hide()

    @pytest.mark.req("T23.history.compared")
    @pytest.mark.parametrize("more", [False, True], ids=["the compared ones chosen", "one more chosen"])
    def test_a_comparison_follows_a_run_that_was_still_going(self, db, more):
        ended = _seed_run(db, **_day(20))
        db.insert_core_result(CoreResultRecord(run_id=ended, core_id=0, passed=True))
        going = _seed_run(db, **_day(21, status="running"))
        db.insert_core_result(CoreResultRecord(run_id=going, core_id=0))
        other = _seed_run(db, **_day(22))
        tab = _flat_tab(db)
        _choose(tab, ended, going)
        tab._compare_btn.click()
        if more:
            _choose_too(tab, other)
        db._execute_raw("UPDATE core_results SET passed=0, finished_at='x' WHERE run_id=?", (going,))
        db._execute_raw("UPDATE runs SET status='completed', cores_passed=0, cores_failed=1 WHERE id=?", (going,))
        tab.refresh()
        cores = tab._core_results_table
        assert (cores.rowCount(), cores.columnCount()) == (1, 5)
        assert [cores.item(0, column).text() for column in (1, 3)] == ["FAIL", "PASS"]
        assert [line.split("  ")[3] for line in tab._events_log.toPlainText().splitlines()[1:]] == ["0P/1F/3?", "4P/0F"]

    @pytest.mark.req("T23.history.compared")
    def test_a_run_shown_while_more_are_chosen_follows_what_it_does(self, db):
        going = _seed_run(db, **_day(20, status="running"))
        db.insert_core_result(CoreResultRecord(run_id=going, core_id=0))
        other = _seed_run(db, **_day(21))
        tab = _flat_tab(db)
        _choose(tab, going)
        _choose_too(tab, other)
        db._execute_raw("UPDATE core_results SET passed=0, finished_at='x' WHERE run_id=?", (going,))
        tab.refresh()
        assert (tab._core_results_table.columnCount(), tab._core_results_table.item(0, 3).text()) == (9, "FAIL")

    @pytest.mark.req("T23.history.compared")
    def test_runs_chosen_all_at_once_show_nothing_until_they_are_compared_and_then_in_sight(self, db):
        for day in (20, 21):
            db.insert_core_result(CoreResultRecord(run_id=_seed_run(db, **_day(day)), core_id=0, passed=True))
        tab = _flat_tab(db)
        tab.show()
        tab._runs_table.selectAll()
        tab.refresh()
        assert not tab._detail_widget.isVisible()
        tab._compare_btn.click()
        assert tab._detail_widget.isVisible()
        assert (tab._core_results_table.rowCount(), tab._core_results_table.columnCount()) == (1, 5)
        tab.hide()

    @pytest.mark.req("T23.history.compared")
    @pytest.mark.parametrize("height", [620, 700, 800])
    @pytest.mark.parametrize("compared", [True, False])
    def test_the_only_core_can_be_read_whole_also_beside_a_scroll_bar(self, db, compared, height):
        said = "an error of a length no window has room for " * 9
        for day in range(20, 28):
            run = _seed_run(db, **_day(day))
            db.insert_core_result(CoreResultRecord(run_id=run, core_id=0, passed=False, error_message=said))
        tab = _flat_tab(db)
        tab.resize(1000, height)
        tab.show()
        _choose(tab, *(_listed(tab) if compared else _listed(tab)[:1]))
        if compared:
            tab._compare_btn.click()
        for _ in range(4):
            _qapp().processEvents()
        cores = tab._core_results_table
        assert cores.horizontalScrollBar().maximum() > 0
        assert cores.visualItemRect(cores.item(0, 0)).bottom() < cores.viewport().height()
        assert cores.verticalScrollBar().maximum() == 0
        tab.hide()

    @pytest.mark.req("T23.history.compared")
    def test_a_comparison_whose_runs_are_gone_is_shown_no_longer(self, db):
        runs = [_seed_run(db, **_day(day)) for day in (20, 21, 22, 23)]
        for run in runs:
            db.insert_core_result(CoreResultRecord(run_id=run, core_id=0, passed=True))
        tab = _flat_tab(db)
        tab.show()
        _choose(tab, *runs[:2])
        tab._compare_btn.click()
        _choose_too(tab, *runs[2:])
        for run in runs[:2]:
            db.delete_run(run)
        tab.refresh()
        assert sorted(_selected(tab)) == runs[2:]
        assert (tab._detail_widget.isVisible(), tab._core_results_table.rowCount()) == (False, 0)
        tab.hide()

    @pytest.mark.req("T23.history.compared")
    def test_a_detail_that_was_cleared_stays_away_when_every_row_is_chosen_and_read_again(self, db):
        runs = [_seed_run(db, **_day(day)) for day in (20, 21, 22)]
        tab = _flat_tab(db)
        tab.show()
        _choose(tab, runs[0])
        tab._runs_table.clearSelection()
        tab._runs_table.selectAll()
        tab.refresh()
        assert sorted(_selected(tab)) == runs
        assert tab._detail_widget.isVisible() is False
        tab.hide()

    @pytest.mark.req("T23.history.quick")
    def test_a_run_without_a_result_shows_no_empty_table_after_one_with_results(self, db):
        full, empty = _seed_run(db, **_day(20)), _seed_run(db, **_day(21))
        db.insert_core_result(CoreResultRecord(run_id=full, core_id=0, passed=True))
        tab = _flat_tab(db)
        tab.resize(1000, 700)
        tab.show()
        heights = []
        for run in (full, empty):
            _choose(tab, run)
            _qapp().processEvents()
            heights.append(tab._core_results_table.height())
        tab.hide()
        assert heights[0] > heights[1] == 0

    @pytest.mark.req("T23.history.quick")
    def test_a_session_that_cannot_be_read_shows_no_empty_table_after_one_that_was_read(self, db, tmp_path):
        for session in (1, 2):
            save_machine_session(db, tmp_path, "completed", session)
        change, _ = UNREADABLE_ROWS[0]
        db._execute_raw(f"UPDATE tuner_sessions SET machine_json={change} WHERE id=2")
        tab = ht.HistoryTab(db)
        tab.resize(1000, 700)
        tab.show()
        heights = []
        for session in (1, 2):
            _choose(tab, session)
            _qapp().processEvents()
            heights.append(tab._core_results_table.height())
        tab.hide()
        assert heights[0] > heights[1] == 0

    @pytest.mark.req("T23.history.compared")
    def test_a_comparison_read_again_stays_where_it_was_scrolled_to(self, db):
        for day in range(20, 28):
            db.insert_core_result(CoreResultRecord(run_id=_seed_run(db, **_day(day)), core_id=0, passed=True))
        tab = _flat_tab(db)
        tab.resize(700, 700)
        tab.show()
        tab._runs_table.selectAll()
        tab._compare_btn.click()
        _qapp().processEvents()
        bar = tab._core_results_table.horizontalScrollBar()
        bar.setValue(bar.maximum())
        place = bar.value()
        tab.refresh()
        _qapp().processEvents()
        assert bar.value() == place > 0
        tab.hide()

    @pytest.mark.req("T23.history.quick")
    def test_a_comparison_shows_the_head_of_its_core_column_whole(self, db):
        for day in (20, 21):
            db.insert_core_result(CoreResultRecord(run_id=_seed_run(db, **_day(day)), core_id=0, passed=True))
        tab = _flat_tab(db)
        cores = tab._core_results_table
        head = cores.horizontalHeader()
        head.setFont(QFont("monospace", 30))
        tab.resize(1000, 700)
        tab.show()
        _choose(tab, 1, 2)
        tab._compare_selected()
        assert cores.columnWidth(0) >= head.fontMetrics().horizontalAdvance("Core") > 50
        tab.hide()

    @pytest.mark.req("T23.history.compared")
    def test_a_comparison_names_runs_of_one_day_apart_and_shows_every_name_and_core(self, db):
        runs = [_seed_run(db, f"2026-07-20T{hour}:15:00+00:00") for hour in ("08", "09", "10", "11", "12")]
        for run, cores in zip(runs, (12, 6, 6, 6, 1), strict=True):
            for core in range(cores):
                db.insert_core_result(CoreResultRecord(run_id=run, core_id=core, passed=True))
        db._execute_raw("UPDATE runs SET started_at='' WHERE id=?", (runs[3],))
        tab = _flat_tab(db)
        cores = tab._core_results_table
        head = cores.horizontalHeader()
        tab.resize(700, 700)
        tab.show()
        for chosen, rows, scrolls in ((runs[2:4], 6, False), (runs, 12, True)):
            _choose(tab, runs[-1])
            assert head.minimumSectionSize() < 50
            frame = 6 + cores.horizontalScrollBar().sizeHint().height()
            assert cores.maximumHeight() == head.height() + cores.rowHeight(0) + frame
            _choose(tab, *chosen)
            tab._compare_selected()
            _qapp().processEvents()
            named = [cores.horizontalHeaderItem(column).text().split("\n") for column in range(cores.columnCount())]
            assert [lines[-1] for lines in named] == ["Core", *["Result", "Duration"] * len(chosen)]
            names = {tuple(lines[:-1]) for lines in named[1:]}
            assert (len(names), (f"Run {runs[3]}",) in names) == (len(chosen), True)
            for column, lines in enumerate(named):
                needed = max(head.fontMetrics().horizontalAdvance(line) for line in lines)
                assert cores.columnWidth(column) > max(needed, cores.sizeHintForColumn(column) - 1)
            assert (cores.horizontalScrollBar().maximum() > 0) is scrolls
            assert head.length() >= cores.viewport().width()
            assert cores.rowCount() == rows
            assert cores.maximumHeight() == min(head.height() + rows * cores.rowHeight(0) + frame, 300)
        tab.hide()

    @pytest.mark.req("T23.history.quick")
    def test_the_cores_of_a_session_are_as_wide_as_what_they_say_and_stay_side_by_side(self, db, tmp_path):
        save_machine_session(db, tmp_path, "completed")
        said = "an error that takes the width of the table"
        db.insert_core_result(CoreResultRecord(run_id=_seed_run(db, **_day(20)), core_id=0, error_message=said))
        tab = _flat_tab(db)
        tab.resize(1200, 700)
        tab.show()
        _choose(tab, 1)
        tab._view_select.setCurrentIndex(tab._view_select.findData(tab.VIEW_TUNER))
        _qapp().processEvents()
        cores = tab._core_results_table
        widths = [cores.columnWidth(column) for column in range(cores.columnCount())]
        assert all(width >= cores.sizeHintForColumn(column) for column, width in enumerate(widths))
        assert sum(widths) < cores.viewport().width()
        tab.hide()

    def test_the_list_has_the_heads_of_the_view_it_shows(self, db, tmp_path):
        save_machine_session(db, tmp_path, "completed")
        _seed_run(db, **_day(20))
        tab = _flat_tab(db)
        for view, heads in ((tab.VIEW_TUNER, ht.SESSION_COLUMNS), (tab.VIEW_ALL, ht.RUN_COLUMNS)):
            tab._view_select.setCurrentIndex(tab._view_select.findData(view))
            assert tuple(tab._runs_table.horizontalHeaderItem(column).text() for column in range(8)) == heads

    @pytest.mark.req("T23.history.quick")
    def test_a_column_has_room_for_the_text_of_its_last_row_too(self):
        table = data_table("Many rows", ["Error"])
        table.setRowCount(1100)
        said = "an error said at some length in the last row"
        table.setItem(1099, 0, QTableWidgetItem(said))
        fit_columns(table)
        assert table.columnWidth(0) >= table.fontMetrics().horizontalAdvance(said)

    @pytest.mark.req("T23.history.quick")
    def test_the_error_in_the_last_row_of_a_long_run_can_be_read_whole_also_after_a_comparison(self, db):
        said = "an error that names what went wrong in the last round of the last core " * 2
        for day in (20, 21, 22):
            _seed_run(db, **_day(day))
        with db.transaction():
            for row in range(1120):
                error = said if row == 1119 else None
                db.insert_core_result(
                    CoreResultRecord(
                        run_id=3, core_id=row % 16, cycle=row // 16, passed=error is None, error_message=error
                    )
                )
        tab = _flat_tab(db)
        tab.resize(1000, 700)
        tab.show()
        cores, widths = tab._core_results_table, []
        for ids in ((3,), (1, 2), (3,)):
            _choose(tab, *ids)
            if len(ids) > 1:
                tab._compare_selected()
            _qapp().processEvents()
            widths.append(cores.columnWidth(cores.columnCount() - 1))
        tab.hide()
        assert min(widths[0], widths[2]) >= cores.fontMetrics().horizontalAdvance(said)

    @pytest.mark.req("T23.history.quick")
    @pytest.mark.parametrize(
        ("view", "table", "wide"),
        [
            ("VIEW_ALL", "_runs_table", ["BIOS"]),
            ("VIEW_TUNER", "_runs_table", ["CPU", "BIOS"]),
            ("VIEW_GROUPED", "_context_table", ["CO Profile", "Notes"]),
        ],
    )
    def test_no_column_cuts_what_it_says_at_a_large_font_and_the_wide_ones_take_the_rest(
        self, db, tmp_path, view, table, wide
    ):
        save_machine_session(db, tmp_path, "completed", session_id=123456)
        _seed_run(db, **_day(20, status="setup changed", context_id=_seed_context(db, "2402", {"0": -20})))
        tab = _tab(db)
        tab._view_mode = getattr(tab, view)
        shown = getattr(tab, table)
        shown.setFont(QFont("monospace", 20))
        tab.resize(2000, 700)
        tab.show()
        _qapp().processEvents()
        heads = [shown.horizontalHeaderItem(column).text() for column in range(shown.columnCount())]
        for column, head in enumerate(heads):
            said = [shown.item(row, column).text() for row in range(shown.rowCount())]
            assert shown.columnWidth(column) >= max(map(shown.fontMetrics().horizontalAdvance, said)), head
            assert shown.columnWidth(column) >= shown.horizontalHeader().sectionSizeHint(column), head
        stretched = QHeaderView.ResizeMode.Stretch
        assert [
            head for column, head in enumerate(heads) if shown.horizontalHeader().sectionResizeMode(column) == stretched
        ] == wide
        tab.hide()

    @pytest.mark.req("T23.history.quick")
    def test_the_cores_of_a_session_stay_side_by_side_however_wide_the_window_is(self, db, tmp_path):
        save_machine_session(db, tmp_path, "completed")
        tab = _sessions_tab(db)
        cores = tab._core_results_table
        tab.show()
        widths = []
        for width in (1000, 2000):
            tab.resize(width, 700)
            _qapp().processEvents()
            widths.append([cores.columnWidth(column) for column in range(cores.columnCount())])
        assert widths[0] == widths[1]
        assert sum(widths[1]) < cores.viewport().width() / 2
        tab.hide()

    @pytest.mark.req("T23.history.uncapped")
    def test_a_long_session_shows_its_log_from_the_first_line_to_the_last(self, db, tmp_path):
        saved = save_machine_session(db, tmp_path, "completed")
        before = len(db.get_tuner_events(saved.session_id))
        for number in range(2500):
            db.insert_tuner_event(saved.session_id, f"line {number}", "boot", "info")
        text = _sessions_tab(db)._events_log.toPlainText()
        assert text.startswith("-- Settings --\n")
        events = text.split("-- Events --\n")[1].split("\n\n")[0].splitlines()
        assert len(events) == before + 2500
        assert (events[before].endswith("line 0"), events[-1].endswith("line 2499")) == (True, True)


class TestSorting:
    def _ordered(self, tab, head):
        table = tab._runs_table
        heads = [table.horizontalHeaderItem(column).text() for column in range(table.columnCount())]
        orders = []
        for order in (Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder):
            table.sortItems(heads.index(head), order)
            orders.append(_listed(tab))
        assert orders[1] == orders[0][::-1]
        return orders[0]

    @pytest.mark.req("T23.history.order")
    @pytest.mark.parametrize(
        ("head", "ordered"),
        [
            ("Duration", [3, 5, 2, 1, 4]),
            ("Cores", [2, 5, 4, 3, 1]),
            ("Result", [3, 5, 1, 4, 2]),
            ("Date", [5, 4, 3, 2, 1]),
        ],
    )
    def test_a_column_of_stress_tests_is_sorted_by_what_it_says_not_by_its_letters(self, db, head, ordered):
        for day, seconds, cores, passed, failed, status in (
            (23, 7200.0, 20, 19, 0, "completed"),
            (22, 600.0, 2, 2, 0, "crashed"),
            (21, 45.0, 16, 16, 0, "completed"),
            (20, 90000.0, 8, 7, 1, "stopped"),
            (19, 100.0, 4, 4, 0, "completed"),
        ):
            counted = {"total_cores": cores, "cores_passed": passed, "cores_failed": failed, "total_seconds": seconds}
            db.create_run(RunRecord(started_at=f"2026-07-{day}T10:00:00+00:00", status=status, **counted))
        assert self._ordered(_flat_tab(db), head) == ordered

    @pytest.mark.req("T23.history.order")
    def test_rows_that_say_the_same_in_the_sorted_column_keep_the_order_they_had(self, db):
        for day in (20, 21, 22):
            _seed_run(db, **_day(day))
        tab = _flat_tab(db)
        tab._runs_table.horizontalHeader().setSortIndicator(1, Qt.SortOrder.AscendingOrder)
        assert _listed(tab) == [3, 2, 1]

    @pytest.mark.req("T23.history.order")
    def test_two_runs_on_both_sides_of_the_clock_change_are_sorted_by_when_they_ran(self, db, monkeypatch):
        monkeypatch.setenv("TZ", "CET-1CEST,M3.5.0,M10.5.0/3")
        time.tzset()
        try:
            for started in ("2026-10-25T00:30:00+00:00", "2026-10-25T01:15:00+00:00"):
                _seed_run(db, started)
            tab = _flat_tab(db)
            shown = [tab._runs_table.item(row, 0).text()[11:16] for row in range(2)]
            assert (_listed(tab), shown) == ([2, 1], ["02:15", "02:30"])
        finally:
            monkeypatch.undo()
            time.tzset()

    @pytest.mark.req("T23.history.order")
    @pytest.mark.parametrize(
        ("head", "ordered"),
        [
            ("Session", [2, 3, 9, 10]),
            ("Date", [2, 3, 9, 10]),
            ("Proven", [10, 9, 3, 2]),
            ("Cores", [10, 2, 3, 9]),
            ("Duration", [9, 2, 10, 3]),
        ],
    )
    def test_a_column_of_sessions_is_sorted_by_what_it_says_not_by_its_letters(self, db, tmp_path, head, ordered):
        lasted = {2: "10:10", 3: "12:00", 9: "10:02", 10: "11:00"}
        proven = {2: (2, 2), 3: (3, 4), 9: (0, 16), 10: (0, 0)}
        for number, until in lasted.items():
            save_machine_session(db, tmp_path, "completed", session_id=number)
            day = f"2026-07-{number:02d}T"
            written = (f"{day}10:00:00+00:00", f"{day}{until}:00+00:00", number)
            db._execute_raw("UPDATE tuner_sessions SET created_at=?, updated_at=? WHERE id=?", written)
        tab = _tab(db)
        tab._view_mode = tab.VIEW_TUNER
        with patch.object(
            tab, "_progress", lambda session: (*proven[session.id], "unread" if session.id == 10 else None)
        ):
            tab.refresh()
        assert self._ordered(tab, head) == ordered

    @pytest.mark.req("T23.history.order")
    def test_runs_that_say_the_same_keep_their_order(self, db):
        for day in (20, 21, 22):
            _seed_run(db, **_day(day))
        tab = _flat_tab(db)
        before = _listed(tab)
        tab._runs_table.sortItems(ht.RUN_COLUMNS.index("Cores"), Qt.SortOrder.AscendingOrder)
        assert _listed(tab) == before


@pytest.mark.req("T23.history.named")
def test_a_session_says_its_processor_and_bios_or_a_dash_and_each_cell_sits_in_the_middle_of_its_line(db, tmp_path):
    for number in (1, 2):
        save_machine_session(db, tmp_path, "completed", session_id=number)
    db._execute_raw("UPDATE tuner_sessions SET cpu_model='', bios_version='' WHERE id=?", (1,))
    db._execute_raw("UPDATE tuner_sessions SET cpu_model='Test 8C', bios_version='2402' WHERE id=?", (2,))
    table = _sessions_tab(db)._runs_table
    assert [[table.item(row, column).text() for column in (3, 7)] for row in (0, 1)] == [
        ["Test 8C", "2402"],
        ["-", "-"],
    ]
    middle = Qt.AlignmentFlag.AlignVCenter
    assert all(table.item(0, column).textAlignment() & middle for column in range(table.columnCount()))


@pytest.mark.req("UI5.scheme")
def test_the_line_over_the_detail_is_quiet_until_a_run_or_session_is_chosen_and_stands_out_for_a_comparison(
    db, tmp_path
):
    save_machine_session(db, tmp_path, "completed")
    for day in (20, 21):
        _seed_run(db, **_day(day))
    worn = [_tab()._detail_info.property(style.SHEET)]
    tab = _sessions_tab(db)
    worn.append(tab._detail_info.property(style.SHEET))
    tab._view_select.setCurrentIndex(tab._view_select.findData(tab.VIEW_ALL))
    worn.append(tab._detail_info.property(style.SHEET))
    _choose(tab, 1)
    worn.append(tab._detail_info.property(style.SHEET))
    _choose(tab, 1, 2)
    tab._compare_btn.click()
    worn.append(tab._detail_info.property(style.SHEET))
    colors = ("COLOR_MUTED", "COLOR_TEXT_DIM", "COLOR_MUTED", "COLOR_TEXT_DIM", "COLOR_ACTIVE")
    assert worn == [f"color: ${color}; padding: 2px;" for color in colors]


class TestProvenCores:
    @pytest.mark.req("UNREAD.shown")
    def test_only_a_session_with_every_core_proven_is_green_and_an_unreadable_one_is_red(self, db, tmp_path):
        for number in (1, 2, 3):
            save_machine_session(db, tmp_path, "completed", session_id=number)
        tab = _tab(db)
        tab._view_mode = tab.VIEW_TUNER
        proven = {1: (2, 2, None), 2: (1, 2, None), 3: (0, 0, "why")}
        with patch.object(tab, "_progress", lambda session: proven[session.id]):
            tab.refresh()
        table = tab._runs_table
        assert [table.item(row, 5).text() for row in range(3)] == ["unreadable", "1/2", "2/2"]
        status = style.STATUS_COLORS["completed"]
        assert [_tints(table, row) for row in range(3)] == [
            [None, None, status, None, None, color, None, None] for color in ("COLOR_FAIL", None, "COLOR_PASS")
        ]
        assert [_tips(table, row) for row in range(3)] == [["", "", "", "", "", "why", "", ""], [""] * 8, [""] * 8]


class TestNamedByItsNumber:
    @pytest.mark.req("T23.history.named")
    def test_a_session_is_listed_and_opened_under_the_number_messages_and_commands_name_it_by(self, db, tmp_path):
        for number in (4, 7):
            save_machine_session(db, tmp_path, "completed", session_id=number)
        tab = _sessions_tab(db)
        assert tab._runs_table.horizontalHeaderItem(0).text() == "Session"
        assert [tab._runs_table.item(row, 0).text() for row in range(2)] == ["7", "4"]
        assert tab._detail_info.text().split("  |  ")[0] == "Session 7"


class TestDeleteTakesWhatWasChosen:
    @pytest.mark.req("T23.history.delete")
    def test_the_sessions_chosen_are_named_and_deleted_however_the_list_moves_under_a_box(self, db, tmp_path):
        for number in (1, 2, 3, 4, 5):
            save_machine_session(db, tmp_path, "completed", session_id=number)
        db.link_session(5, 4, "continue")
        tab = _sessions_tab(db)
        _choose(tab, 4, 2, 1)

        def a_session_comes_while_it_is_read(*_told):
            save_machine_session(db, tmp_path, "completed", session_id=6)
            tab.refresh()

        with (
            patch("corecycler.gui.history_tab.QMessageBox.warning", side_effect=a_session_comes_while_it_is_read),
            patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()) as ask,
        ):
            tab._delete_btn.click()
        assert "tuner session(s) 2, 1 and all" in ask.call_args.args[2]
        assert sorted(session.id for session in db.list_machine_sessions()) == [3, 4, 5, 6]

    @pytest.mark.req("T23.history.delete")
    def test_the_question_names_the_setup_and_once_it_is_gone_no_other_is_chosen(self, db):
        kept = _seed_context(db, "2403", {"0": -25})
        gone = _seed_context(db, "", {"0": -20})
        for day, setup in ((20, kept), (21, gone), (22, gone)):
            _seed_run(db, **_day(day, context_id=setup))
        tab = _grouped_tab(db)
        tab._context_table.selectRow([ctx.id for ctx in tab._contexts].index(gone))
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()) as ask:
            tab._delete_btn.click()
            assert ask.call_args.args[2].endswith(
                "ALL 2 associated test run(s). This cannot be undone.\nBIOS -, CO all -20"
            )
            assert (tab._selected_setups(), tab._runs_table.rowCount(), tab._delete_btn.isEnabled()) == ([], 0, False)
            tab._delete_btn.click()
            assert ask.call_count == 1
            tab.refresh()
            tab._delete_btn.click()
            assert (tab._selected_setups(), tab._runs_table.rowCount(), ask.call_count) == ([], 0, 1)
            tab._context_table.selectRow([ctx.id for ctx in tab._contexts].index(kept))
            assert (tab._selected_setups(), tab._runs_table.rowCount()) == ([kept], 1)
            tab._delete_btn.click()
        assert "\nBIOS 2403, CO all -25" in ask.call_args.args[2]
        assert (db.list_contexts(), db.list_runs()) == ([], [])

    @pytest.mark.req("T23.history.delete")
    def test_deleting_the_last_run_of_a_setup_leaves_no_other_setup_chosen(self, db):
        kept, emptied = _seed_context(db, "2403", {"0": -25}), _seed_context(db, "2402", {"0": -20})
        _seed_run(db, **_day(20, context_id=kept))
        last = _seed_run(db, **_day(21, context_id=emptied))
        tab = _grouped_tab(db)
        tab._context_table.selectRow([ctx.id for ctx in tab._contexts].index(emptied))
        _choose(tab, last)
        with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()):
            tab._delete_btn.click()
        for _ in range(2):
            assert [ctx.id for ctx in tab._contexts] == [kept]
            assert (tab._selected_setups(), tab._delete_btn.isEnabled()) == ([], False)
            tab.refresh()

    @pytest.mark.req("T23.history.delete")
    def test_the_first_setup_of_an_empty_history_is_chosen_when_it_comes(self, db):
        tab = _grouped_tab(db)
        assert tab._selected_setups() == []
        setup = _seed_context(db, "2403", {"0": -25})
        _seed_run(db, **_day(20, context_id=setup))
        tab.refresh()
        assert tab._selected_setups() == [setup]


class TestARunBeingRecorded:
    @pytest.mark.req("T23.history.recording")
    @pytest.mark.parametrize(
        "holder",
        [
            "corecycler-gui 5 2026-07-21T12:00:00+02:00",
            "corecycler-gui 5 2026-07-21T12:00:01+02:00",
            "corecycler-tuner 5 2026-07-21T12:00:00+02:00",
            None,
        ],
        ids=["this test's", "a later test's", "the tuner's", "none"],
    )
    @pytest.mark.parametrize("listed", [True, False], ids=["listed", "begun since"])
    @pytest.mark.parametrize("by_setup", [True, False], ids=["by its setup", "by itself"])
    def test_a_run_a_window_still_records_is_not_deleted_and_a_leftover_one_is(
        self, db, monkeypatch, holder, listed, by_setup
    ):
        cid = _seed_context(db, "2402", {"0": -20})
        _seed_run(db, **_day(20, context_id=cid))
        running = _day(21, context_id=cid, status="running")
        if listed:
            _seed_run(db, **running)
        tab = _grouped_tab(db)
        if not listed:
            _seed_run(db, **running)
        if not by_setup:
            _choose(tab, *_listed(tab))
        monkeypatch.setattr(heavy_test_lock, "heavy_test_holder", lambda: holder)
        with (
            patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()) as ask,
            patch("corecycler.gui.history_tab.QMessageBox.warning") as warn,
        ):
            tab._delete_btn.click()
        held = holder == "corecycler-gui 5 2026-07-21T12:00:00+02:00" and (listed or by_setup)
        assert (warn.called, ask.called) == (held, not held)
        left = {run.id for run in db.list_runs()}
        if held:
            assert (warn.call_args.args[1], left) == ("Run Active", {1, 2})
        else:
            assert left == (set() if by_setup or listed else {2})
            assert not by_setup or "ALL 2 associated test run(s)" in ask.call_args.args[2]

    @pytest.mark.req("T23.history.recording")
    def test_a_run_that_has_ended_or_is_gone_is_not_being_recorded_though_a_test_still_runs(self, db, monkeypatch):
        gone, ended = _seed_run(db, **_day(21)), _seed_run(db, **_day(21))
        tab = _flat_tab(db)
        db.delete_run(gone)
        monkeypatch.setattr(heavy_test_lock, "heavy_test_holder", lambda: "corecycler-gui 5 2026-07-21T12:00:00+02:00")
        assert not tab._still_recorded([gone, ended])


HISTORY_CONTROLS = {
    "Delete Selected": "after a yes, deletes the selected runs, setups or sessions",
    "Compare Selected": "compares the selected runs core by core",
    "Load these values into Curve-Tuner": "fills in the session's values and their Curve Shaper on the Curve-Tuner tab",
    "QTableCornerButton": "Qt's, hidden with the row headers, so nothing reaches it",
}
HISTORY_INPUTS = {"_view_select": "chooses the view: tuning sessions, stress tests by setup, or every stress test"}
HISTORY_TABLES = {
    "setup row selected": "the runs table shows that setup's runs and the detail closes",
    "setup row clicked": "the runs of the clicked setup are shown again and the detail closes",
    "setup right-click": "offers Add Note...",
    "run rows selected": "Delete and Compare follow the selection and the run's or session's detail opens",
    "run right-click": "offers the exports, Compare and Delete for the selected runs",
}


def _flat_tab(db):
    tab = _tab(db)
    tab._view_mode = tab.VIEW_ALL
    tab.refresh()
    return tab


@pytest.mark.req("T23.contract.history")
def test_every_control_of_the_history_tab_is_listed_with_its_reaction(db):
    from PySide6.QtWidgets import QAbstractButton, QAbstractSpinBox, QComboBox, QLineEdit

    tab = _tab(db)
    assert {b.text() or b.metaObject().className() for b in tab.findChildren(QAbstractButton)} == set(HISTORY_CONTROLS)
    assert set(tab.findChildren(QComboBox)) == {getattr(tab, name) for name in HISTORY_INPUTS}
    assert [*tab.findChildren(QAbstractSpinBox), *tab.findChildren(QLineEdit)] == []


@pytest.mark.req("T23.contract.history")
@pytest.mark.parametrize("connected", [True, False])
def test_the_view_box_switches_the_view_only_through_its_connection(db, connected):
    tab = _tab(db)
    if not connected:
        tab._view_select.currentIndexChanged.disconnect()
    tab._view_select.setCurrentIndex(tab._view_select.findData(tab.VIEW_ALL))
    assert (tab._view_mode == tab.VIEW_ALL) is connected


@pytest.mark.req("T23.contract.history")
@pytest.mark.parametrize("connected", [True, False])
def test_delete_selected_deletes_only_through_its_connection(db, connected):
    _seed_run(db, "2026-07-20T10:00:00+00:00")
    tab = _flat_tab(db)
    tab._runs_table.selectRow(0)
    if not connected:
        tab._delete_btn.clicked.disconnect()
    with patch("corecycler.gui.history_tab.QMessageBox.question", return_value=_yes()):
        tab._delete_btn.click()
    assert (db.list_runs() == []) is connected


@pytest.mark.req("T23.contract.history")
@pytest.mark.parametrize("connected", [True, False])
def test_compare_selected_compares_only_through_its_connection(db, connected):
    _seed_run(db, "2026-07-20T10:00:00+00:00")
    _seed_run(db, "2026-07-21T10:00:00+00:00")
    tab = _flat_tab(db)
    tab._runs_table.selectAll()
    if not connected:
        tab._compare_btn.clicked.disconnect()
    tab._compare_btn.click()
    assert ("Run Comparison" in tab._events_log.toPlainText()) is connected


@pytest.mark.req("T23.contract.history")
@pytest.mark.parametrize("connected", [True, False])
def test_load_these_values_sends_them_only_through_its_connection(db, tmp_path, connected):
    save_machine_session(db, tmp_path, "completed")
    tab = _tab(db)
    tab._view_mode = tab.VIEW_TUNER
    tab.refresh()
    sent = []
    tab.load_profile_requested.connect(sent.append)
    if not connected:
        tab._load_co_btn.clicked.disconnect()
    tab._load_co_btn.click()
    assert bool(sent) is connected


@pytest.mark.req("T23.contract.history")
@pytest.mark.parametrize("connected", [True, False])
def test_selecting_a_setup_shows_its_runs_only_through_its_connection(db, connected):
    one = _seed_context(db, "2402", {"0": -20})
    two = _seed_context(db, "2403", {"0": -25})
    _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=one)
    _seed_run(db, "2026-07-21T10:00:00+00:00", context_id=two)
    _seed_run(db, "2026-07-22T10:00:00+00:00", context_id=two)
    tab = _grouped_tab(db)
    tab._context_table.selectRow(0)
    if not connected:
        tab._context_table.selectionModel().selectionChanged.disconnect()
    tab._context_table.selectRow(1)
    assert (tab._runs_table.rowCount() == 1) is connected


@pytest.mark.req("T23.contract.history")
@pytest.mark.parametrize("connected", [True, False])
def test_clicking_the_selected_setup_closes_the_detail_only_through_its_connection(db, connected):
    cid = _seed_context(db, "2402", {"0": -20})
    _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
    tab = _grouped_tab(db)
    tab._context_table.selectRow(0)
    tab._runs_table.selectRow(0)
    assert not tab._detail_widget.isHidden()
    if not connected:
        tab._context_table.clicked.disconnect()
    tab._context_table.clicked.emit(tab._context_table.model().index(0, 0))
    assert tab._detail_widget.isHidden() is connected


@pytest.mark.req("T23.contract.history")
@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize("table", ["_context_table", "_runs_table"])
def test_a_right_click_opens_its_menu_only_through_its_connection(db, monkeypatch, table, connected):
    cid = _seed_context(db, "2402", {"0": -20})
    _seed_run(db, "2026-07-20T10:00:00+00:00", context_id=cid)
    tab = _grouped_tab(db)
    tab._context_table.selectRow(0)
    tab._runs_table.selectRow(0)
    menu = MagicMock()
    monkeypatch.setattr(ht, "QMenu", menu)
    if not connected:
        getattr(tab, table).customContextMenuRequested.disconnect()
    getattr(tab, table).customContextMenuRequested.emit(_point())
    assert menu.return_value.exec.called is connected


@pytest.mark.req("T23.contract.history")
@pytest.mark.parametrize("connected", [True, False])
def test_selecting_a_run_opens_its_detail_only_through_its_connection(db, connected):
    _seed_run(db, "2026-07-20T10:00:00+00:00")
    tab = _flat_tab(db)
    if not connected:
        tab._runs_table.selectionModel().selectionChanged.disconnect()
    tab._runs_table.selectRow(0)
    assert tab._delete_btn.isEnabled() is connected

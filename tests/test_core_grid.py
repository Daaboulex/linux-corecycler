"""CoreGridWidget + CoreCell: CCD layout, state transitions, telemetry injection."""

from __future__ import annotations

import sys as _sys
from itertools import pairwise

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from corecycler.engine.scheduler import CoreTestStatus
from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.gui.style import SHEET, STATE_COLORS, TUNER_PHASE_LABELS
from corecycler.gui.widgets.core_grid import LIST_WIDTH


def _qapp():
    return QApplication.instance() or QApplication([])


def _topo(ccds=2, vcache_ccd=None):
    topo = CPUTopology(model_name="Test", family=26, model=0x44, physical_cores=8, ccds=ccds)
    per = 8 // ccds
    for cid in range(8):
        ccd = cid // per
        topo.cores[cid] = PhysicalCore(
            core_id=cid,
            ccd=ccd,
            ccx=None,
            logical_cpus=(cid, cid + 8),
            has_vcache=(ccd == vcache_ccd),
        )
    return topo


def _grid(topo=None):
    _qapp()
    from corecycler.gui.widgets.core_grid import CoreGridWidget

    return CoreGridWidget(topo)


def _cell_texts_stand_apart(cell) -> bool:
    drawn = []
    for label in (cell._header_label, cell._status_label, cell._detail_label, cell._time_label):
        wide = label.fontMetrics().horizontalAdvance(label.text())
        if wide > label.width():
            return False
        if wide:
            on_the_right = bool(label.alignment() & Qt.AlignmentFlag.AlignRight)
            start = label.x() + (label.width() - wide if on_the_right else 0)
            drawn.append((start, start + wide))
    gaps = [after[0] - before[1] for before, after in pairwise(drawn)]
    return min(gaps) >= 3 and drawn[-1][1] <= cell.width()


def _unread_ccd_topo():
    topo = _topo(ccds=2)
    topo.cores[2] = PhysicalCore(core_id=2, ccd=None, ccx=None, logical_cpus=(2, 10))
    return topo


@pytest.mark.req("T23.window.ccd")
def test_cores_whose_ccd_was_not_read_come_last_under_ccd_unread():
    from corecycler.gui.widgets.core_grid import ccd_groups

    grouped = [(heading, [core.core_id for core in cores]) for heading, cores in ccd_groups(_unread_ccd_topo())]
    assert grouped == [("CCD 0", [0, 1, 3]), ("CCD 1", [4, 5, 6, 7]), ("CCD unread", [2])]


@pytest.mark.req("T23.window.ccd")
def test_the_grid_and_the_monitor_head_an_unread_ccd_as_unread():
    from PySide6.QtWidgets import QLabel

    from corecycler.gui.monitor_tab import MonitorTab
    from tests._sensors import FakeSensors

    grid = _grid(_unread_ccd_topo())
    monitor = MonitorTab(FakeSensors(), False, topology=_unread_ccd_topo())
    for widget in (grid, monitor):
        headings = [label.text() for label in widget.findChildren(QLabel) if label.text().startswith("CCD ")]
        assert headings[-1] == "CCD unread"
    assert grid._cells[2].ccd is None


class TestGrid:
    def test_dual_ccd_builds_a_cell_per_core(self):
        grid = _grid(_topo(ccds=2))
        assert sorted(grid._cells) == list(range(8))

    def test_empty_topology_builds_no_cells(self):
        grid = _grid(CPUTopology())
        assert grid._cells == {}

    def test_rebuild_replaces_cells_cleanly(self):
        grid = _grid(_topo(ccds=2))
        grid.set_topology(_topo(ccds=1))
        assert sorted(grid._cells) == list(range(8))

    def test_vcache_flag_carried_to_cell(self):
        grid = _grid(_topo(ccds=2, vcache_ccd=0))
        assert grid._cells[0].has_vcache is True
        assert grid._cells[7].has_vcache is False

    @pytest.mark.req("UI5.scheme")
    @pytest.mark.parametrize("errors", [0, 1])
    @pytest.mark.parametrize("state", STATE_COLORS)
    def test_a_core_wears_its_state_s_colours_and_a_wide_border_while_tested_or_not_passed(self, state, errors):
        grid = _grid(_topo())
        grid.update_core_status(0, CoreTestStatus(core_id=0, state=state, errors=errors))
        back, text, edge = STATE_COLORS[state]
        width = 2 if state in ("testing", "failed", "unjudged") else 1
        cell, labels = grid._cells[0].property(SHEET).split(" QLabel ")
        assert f"background-color: ${back}; border: {width}px solid ${edge};" in cell
        assert f"color: ${text};" in labels

    def test_update_unknown_core_is_noop(self):
        grid = _grid(_topo())
        grid.update_core_status(999, CoreTestStatus(core_id=999, state="failed"))

    @pytest.mark.req("RUN.verdict")
    def test_a_core_without_a_verdict_says_so_with_its_errors(self):
        grid = _grid(_topo())
        grid.update_core_status(0, CoreTestStatus(core_id=0, state="unjudged", errors=2))
        assert grid._cells[0]._status_label.text() == "No verdict (2e)"

    @pytest.mark.req("RUN.live")
    @pytest.mark.parametrize(
        ("phase", "said"),
        [
            ("stress", "Stress"),
            ("variable load", "Changing load"),
            ("idle stability", "Idle watch"),
            ("late machine checks", "Log check"),
            ("inter-core idle", "Pause"),
        ],
    )
    def test_the_core_under_test_names_what_it_does_in_words_that_fit(self, phase, said):
        grid = _grid(_topo())
        grid.resize(LIST_WIDTH, 400)
        for errors, count in ((0, ""), (250, " (250e)")):
            grid.update_core_status(
                0,
                CoreTestStatus(core_id=0, state="testing", current_phase=phase, errors=errors, elapsed_seconds=3599.0),
            )
            grid.show()
            QApplication.processEvents()
            assert grid._cells[0]._status_label.text() == said + count
            assert _cell_texts_stand_apart(grid._cells[0])

    @pytest.mark.req("UI5.core_list")
    @pytest.mark.parametrize("phase", TUNER_PHASE_LABELS)
    def test_a_core_the_tuner_holds_shows_its_phase_value_and_time_side_by_side(self, phase):
        grid = _grid(_topo())
        grid.resize(LIST_WIDTH, 400)
        grid.show()
        grid.update_core_status(0, CoreTestStatus(core_id=0, state="testing", elapsed_seconds=3599.0))
        grid.update_core_telemetry(0, tuner_value=-50, tuner_phase=phase)
        QApplication.processEvents()
        cell = grid._cells[0]
        assert (cell._detail_label.text(), cell._time_label.text()) == ("tuner -50", "59m 59s")
        assert _cell_texts_stand_apart(cell)

    @pytest.mark.req("UI5.core_list")
    def test_the_list_needs_the_same_height_while_a_core_is_tested_as_at_rest(self):
        grid = _grid(_topo(ccds=2))
        rest = grid.minimumHeight()
        assert grid.layout().minimumSize().height() < rest
        grid.update_core_status(3, CoreTestStatus(core_id=3, state="testing"))
        grid.update_core_telemetry(3, freq_mhz=5200)
        assert grid.layout().minimumSize().height() == grid.minimumHeight() == rest
        grid.set_topology(_topo(ccds=1))
        assert grid.minimumHeight() < rest

    @pytest.mark.req("UI5.core_list")
    def test_a_core_has_a_second_line_only_while_it_is_tested_and_something_was_read(self):
        from corecycler.gui.widgets.core_grid import CELL_HEIGHT_ACTIVE, CELL_HEIGHT_NORMAL

        grid = _grid(_topo())
        cell = grid._cells[0]

        def second_line():
            line = cell._telemetry_label
            return cell.height(), line.isVisibleTo(cell), line.text()

        grid.update_core_telemetry(0, freq_mhz=5200)
        assert second_line() == (CELL_HEIGHT_NORMAL, False, "")
        grid.update_core_status(0, CoreTestStatus(core_id=0, state="testing"))
        grid.update_core_telemetry(0, tuner_value=-30, tuner_phase="fine")
        assert second_line() == (CELL_HEIGHT_NORMAL, False, "")
        for state in STATE_COLORS:
            grid.update_core_status(0, CoreTestStatus(core_id=0, state="testing"))
            grid.update_core_telemetry(0, freq_mhz=5200)
            grid.update_core_status(0, CoreTestStatus(core_id=0, state="testing", elapsed_seconds=1.0))
            assert second_line() == (CELL_HEIGHT_ACTIVE, True, "5200MHz")
            if state != "testing":
                grid.update_core_status(0, CoreTestStatus(core_id=0, state=state))
                grid.update_core_telemetry(0, freq_mhz=5200)
                assert second_line() == (CELL_HEIGHT_NORMAL, False, "")

    def test_telemetry_injection_while_testing(self):
        grid = _grid(_topo())
        grid.update_core_status(0, CoreTestStatus(core_id=0, state="testing"))
        grid.update_core_telemetry(
            0, freq_mhz=5200, temp_c=78, vcore_v=1.234, stretch_pct=2.5, tuner_value=-30, tuner_phase="confirm"
        )
        assert "tuner -30" in grid._cells[0]._detail_label.text()
        assert "CO" not in grid._cells[0]._detail_label.text()
        assert "5200MHz" in grid._cells[0]._telemetry_label.text()

    @pytest.mark.req("RUN.live")
    @pytest.mark.parametrize(("state", "said"), [("pending", "Pending"), ("mem_stress", "Mem stress")])
    def test_a_reset_puts_every_core_in_one_state_with_nothing_left_of_a_run_or_the_tuner(self, state, said):
        grid = _grid(_topo())
        grid.update_core_status(0, CoreTestStatus(core_id=0, state="failed", errors=2, elapsed_seconds=90.0))
        grid.update_core_telemetry(1, tuner_value=-30, tuner_phase="confirm")
        grid.reset(state)
        cells = grid._cells.values()
        assert {cell._status_label.text() for cell in cells} == {said}
        assert {(cell._time_label.text(), cell._detail_label.text()) for cell in cells} == {("", "")}

    @pytest.mark.req("RUN.live")
    @pytest.mark.parametrize(
        ("of_tuner", "state", "held"),
        [(False, "failed", True), (False, "testing", True), (False, "pending", False), (True, "testing", False)],
    )
    def test_a_core_holds_a_test_result_only_where_a_test_by_hand_left_one(self, of_tuner, state, held):
        grid = _grid(_topo())
        grid.update_core_status(0, CoreTestStatus(core_id=0, state=state), of_tuner=of_tuner)
        assert grid.holds_a_test_result() is held

    @pytest.mark.req("RUN.live")
    def test_a_core_the_tuner_only_timed_is_forgotten_with_its_session_and_a_result_by_hand_is_not(self):
        grid = _grid(_topo())
        grid.update_core_status(0, CoreTestStatus(core_id=0, state="testing", elapsed_seconds=5.0), of_tuner=True)
        grid.update_core_status(1, CoreTestStatus(core_id=1, state="failed"))
        grid.forget_session(0)
        grid.forget_session(1)
        assert [grid._cells[core]._state for core in (0, 1)] == ["pending", "failed"]

    def test_telemetry_unknown_core_is_noop(self):
        grid = _grid(_topo())
        grid.update_core_telemetry(999, freq_mhz=5000)

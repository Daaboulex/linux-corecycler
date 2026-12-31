"""Results dashboard — per-core pass/fail table, error log, summary."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QSplitter,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from corecycler.gui.style import PENDING_VALUE, STATE_COLORS, duration_str, state_label, tint, wear
from corecycler.gui.widgets import data_table
from corecycler.gui.widgets import table_item as _item

if TYPE_CHECKING:
    from corecycler.engine.scheduler import CoreTestStatus


class ResultsTab(QWidget):
    """Results dashboard with per-core table and error log."""

    def __init__(self) -> None:
        super().__init__()
        self._setup_ui()

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)

        summary_group = QGroupBox("Summary")
        summary_layout = QHBoxLayout(summary_group)

        self._total_label = QLabel()
        self._passed_label = QLabel()
        wear(self._passed_label, "color: $COLOR_PASS; font-weight: bold;")
        self._failed_label = QLabel()
        wear(self._failed_label, "color: $COLOR_FAIL; font-weight: bold;")
        self._unjudged_label = QLabel()
        wear(self._unjudged_label, "color: $COLOR_WARN; font-weight: bold;")
        self._elapsed_label = QLabel()
        self._cycle_label = QLabel()
        self._show_no_summary()

        summary_widgets = [
            self._total_label,
            self._passed_label,
            self._failed_label,
            self._unjudged_label,
            self._elapsed_label,
            self._cycle_label,
        ]
        for w in summary_widgets:
            w.setFont(QFont("monospace", 10))
            summary_layout.addWidget(w)

        layout.addWidget(summary_group)

        splitter = QSplitter(Qt.Orientation.Vertical)

        self._table = data_table(
            "Results per core", ["Core", "CCD", "Status", "Errors", "Iterations", "Time", "Last Error"]
        )
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(0, 60)
        self._table.setColumnWidth(1, 50)
        self._table.setColumnWidth(3, 60)
        self._table.setColumnWidth(4, 80)
        self._table.setAlternatingRowColors(True)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        splitter.addWidget(self._table)

        log_group = QGroupBox("Test Log")
        log_layout = QVBoxLayout(log_group)
        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setFont(QFont("monospace", 9))
        self._log.setMaximumBlockCount(1000)
        log_layout.addWidget(self._log)
        splitter.addWidget(log_group)

        splitter.setSizes([400, 200])
        layout.addWidget(splitter)

        self._row_by_core: dict[int, int] = {}

    def _show_no_summary(self) -> None:
        self._total_label.setText(f"Cores: {PENDING_VALUE}")
        self._passed_label.setText(f"Passed: {PENDING_VALUE}")
        self._failed_label.setText(f"Failed: {PENDING_VALUE}")
        self._unjudged_label.setText(f"No verdict: {PENDING_VALUE}")
        self._elapsed_label.setText("Start a test to see results")
        self._cycle_label.setText("")

    def init_cores(self, core_statuses: dict[int, CoreTestStatus]) -> None:
        """Initialize the table with core entries; clears the previous run's results and summary."""
        self._show_no_summary()
        self._log.clear()
        self._table.setRowCount(len(core_statuses))
        self._row_by_core.clear()

        for row, (core_id, status) in enumerate(sorted(core_statuses.items())):
            self._row_by_core[core_id] = row
            self._set_row(row, core_id, status)

    def update_core(self, core_id: int, status: CoreTestStatus) -> None:
        """Update a core's row. A core the run did not choose gets one once something showed about it."""
        row = self._row_by_core.get(core_id)
        if row is None:
            row = self._row_by_core[core_id] = self._table.rowCount()
            self._table.insertRow(row)
        self._set_row(row, core_id, status)

    def add_error(self, core_id: int, message: str) -> None:
        """Add an error entry to the log."""
        self._log.appendPlainText(f"[Core {core_id}] ERROR: {message}")

    def add_log(self, core_id: int, message: str) -> None:
        """Add an informational entry to the log."""
        self._log.appendPlainText(f"[Core {core_id}] {message}")

    def add_note(self, text: str) -> None:
        """Add what concerns the whole run to the log."""
        self._log.appendPlainText(text)

    def update_summary(
        self,
        *,
        total: int,
        passed: int,
        failed: int,
        unjudged: int,
        elapsed: float,
        cycle: int,
        total_cycles: int,
    ) -> None:
        self._total_label.setText(f"Cores: {total}")
        self._passed_label.setText(f"Passed: {passed}")
        self._failed_label.setText(f"Failed: {failed}")
        self._unjudged_label.setText(f"No verdict: {unjudged}")

        self._elapsed_label.setText(f"Elapsed: {duration_str(elapsed)}")
        self._cycle_label.setText(f"Cycle: {cycle}/{total_cycles}")

    def _set_row(self, row: int, core_id: int, status: CoreTestStatus) -> None:
        self._table.setItem(row, 0, _item(str(core_id), Qt.AlignmentFlag.AlignCenter))
        ccd_text = str(status.ccd) if status.ccd is not None else "-"
        self._table.setItem(row, 1, _item(ccd_text, Qt.AlignmentFlag.AlignCenter))

        status_item = _item(state_label(status.state), Qt.AlignmentFlag.AlignCenter)
        _, fg, _border = STATE_COLORS.get(status.state, STATE_COLORS["pending"])
        tint(status_item, fg)
        self._table.setItem(row, 2, status_item)

        errors_item = _item(str(status.errors), Qt.AlignmentFlag.AlignCenter)
        if status.errors > 0:
            tint(errors_item, "COLOR_FAIL")
        self._table.setItem(row, 3, errors_item)

        self._table.setItem(row, 4, _item(str(status.iterations), Qt.AlignmentFlag.AlignCenter))

        self._table.setItem(row, 5, _item(duration_str(status.elapsed_seconds), Qt.AlignmentFlag.AlignCenter))

        error_item = _item(status.last_error or "-")
        if status.last_error:
            error_item.setToolTip(status.last_error)
        self._table.setItem(row, 6, error_item)

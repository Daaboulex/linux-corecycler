"""History browser tab — browse past runs grouped by tuning context."""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, Signal, Slot
from PySide6.QtGui import QFont, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from corecycler.engine import detector as kernel
from corecycler.engine.backends import BACKEND_REGISTRY, get_backend
from corecycler.engine.backends.base import VERDICT_WORDS
from corecycler.engine.heavy_test_lock import GUI_TOOL, held_since
from corecycler.gui.style import (
    SESSION_STATUS_LABELS,
    STATUS_COLORS,
    duration_str,
    event_text,
    font_mono,
    power_text,
    scheduler_phase_label,
    shown_status,
    span_seconds,
    stage_label,
    tint,
    tuner_phase_label,
    verdict_text,
    wear,
    write_html,
)
from corecycler.gui.tuner_tab import ORDER_LABELS, THREADS, scope_text, settings_lines
from corecycler.gui.widgets import WholeLine, data_table, fit_columns, labelled, let_the_wheel_pass
from corecycler.gui.widgets import table_item as _item
from corecycler.history.context import bios_change_judged, last_recorded_bios, told_apart_by_less
from corecycler.history.db import ENDED_EARLY, SETUP_CHANGED, core_verdicts
from corecycler.history.timefmt import format_local
from corecycler.smu.pmtable import stretch_pct
from corecycler.smu.writer_lock import running_driver
from corecycler.tuner.live import (
    MHZ_BIN,
    ONE_CORE_STAGES,
    TEMP_BIN,
    UnreadableEvidenceError,
    evidence_of,
    own_peaks,
    read_stored,
)
from corecycler.tuner.machine.session import SHAPER
from corecycler.tuner.machine.types import Phase
from corecycler.tuner.wording import FACT_NAMES, shaper_table, table_words

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from corecycler.history.db import (
        CoreResultRecord,
        EventRecord,
        HistoryDB,
        MachineSessionRecord,
        RunRecord,
        TuningContextRecord,
    )


VIEW_LABELS = {"grouped": "Stress tests by setup", "all": "All stress tests", "tuner": "Tuning sessions"}
STRESS_TESTS = "Stress tests"
RUN_COLUMNS = ("Date", "Backend", "Mode", "Result", "Duration", "Status", "Cores", "BIOS")
SESSION_COLUMNS = ("Session", "Date", "Status", "CPU", "Cores", "Proven", "Duration", "BIOS")
ORIGINS = {"continue": "continued from", "restart": "started over from", "both": "Both mode on the split of"}


def tested(test: dict) -> str:
    if test["stage"] in ONE_CORE_STAGES:
        threads = THREADS.get(test["klass"], test["klass"])
        return f"core {test['core']}, {stage_label(test['stage'])}, {threads}, at {test['value']}"
    return f"{stage_label(test['stage'])}, {scope_text(test)}"


def open_test_text(test: dict, newest: bool, boot: str, driver: bool) -> str:
    if test["boot_id"] != boot:
        return "no verdict: its boot ended"
    return "running" if newest and driver else "no verdict: the driver stopped"


def counts_html(counts: Counter[str]) -> str:
    """How many there are of each state, each in its color. A line breaks between two states, never inside one."""
    order = [*SESSION_STATUS_LABELS, *sorted(set(counts) - set(SESSION_STATUS_LABELS))]
    said = {status: f"{SESSION_STATUS_LABELS.get(status, status)}: {counts[status]}" for status in order}
    return "&nbsp;&nbsp; ".join(
        f'<span style="color: ${STATUS_COLORS.get(status, "COLOR_MUTED")};">{text.replace(" ", "&nbsp;")}</span>'
        for status, text in said.items()
        if counts[status]
    )


def ended_text(test: dict) -> str:
    try:
        cores = sorted({record["core"] for record in evidence_of(test)["records"]})
    except UnreadableEvidenceError:
        return f"{verdict_text(test['verdict'])}, evidence not readable"
    checks = f", machine check on core {', '.join(map(str, cores))}" if cores else ""
    return f"{verdict_text(test['verdict'])}{checks}"


def coverage_text(coverage_json: str | None, core: int) -> str:
    if coverage_json is None:
        return ""
    record = json.loads(coverage_json).get(str(core))
    if record is None:
        return ""
    cells, unreadable = record["cells"], record["unreadable_s"]
    said = (
        []
        if not cells
        else [
            f"covered {min(c[0] for c in cells)}-{max(c[0] for c in cells) + MHZ_BIN} MHz"
            f" at {min(c[1] for c in cells)}-{max(c[1] for c in cells) + TEMP_BIN} C"
            f" for {sum(c[2] for c in cells):.1f} s"
        ]
    )
    if unreadable:
        said.append(f"{unreadable:.1f} s unreadable")
    return "  " + ", ".join(said) if said else ""


class HistoryTab(QWidget):
    """Tab showing historical test runs grouped by tuning context."""

    load_profile_requested = Signal(object, arguments=["offsets_by_core"])
    load_shaper_requested = Signal(object, arguments=["margins_by_band"])

    VIEW_GROUPED = "grouped"
    VIEW_ALL = "all"
    VIEW_TUNER = "tuner"

    def __init__(self, db: HistoryDB | None = None) -> None:
        super().__init__()
        self._db = db
        self._runs: list[RunRecord] = []
        self._contexts: list[TuningContextRecord] = []
        self._context_runs: dict[int | None, list[RunRecord]] = {}
        self._view_mode = self.VIEW_GROUPED
        self._bios_warning: str = ""
        self._displayed_runs: list[RunRecord] = []
        self._detailed: list[int] = []
        self._tuner_sessions: list[MachineSessionRecord] = []
        self._selected_tuner_session: MachineSessionRecord | None = None
        self._initial_load = True
        self._setup_ui()
        if db:
            self.refresh()

    def set_bios_warning(self, warning: str) -> None:
        """Show the BIOS version warning in the summary bar."""
        self._bios_warning = warning
        self._bios_label.setText(self._bios_warning)
        self._bios_label.setVisible(True)

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)

        summary_group = QGroupBox("")
        summary_rows = QVBoxLayout(summary_group)
        counts_row = QHBoxLayout()
        controls_row = QHBoxLayout()
        self._bios_label = QLabel("")
        summary_rows.addLayout(counts_row)
        summary_rows.addWidget(self._bios_label)
        summary_rows.addLayout(controls_row)

        self._total_label = QLabel(
            "Stress test runs: 0" if self._db else "History is off: no history database is open, so nothing is shown"
        )
        self._counts_label = QLabel("")
        self._counts_label.setTextFormat(Qt.TextFormat.RichText)
        self._counts_label.setWordWrap(True)
        wear(self._counts_label, "font-weight: bold;")

        for w in (self._total_label, self._counts_label):
            w.setFont(QFont("monospace", 10))
        counts_row.addWidget(self._total_label)
        counts_row.addWidget(self._counts_label, 1)  # equivalent-mutant(change constant): it alone stretches

        self._bios_label.setFont(font_mono(9))
        wear(self._bios_label, "color: $COLOR_WARN; font-weight: bold;")
        self._bios_label.setVisible(False)

        self._view_select = QComboBox()
        let_the_wheel_pass(self._view_select)
        controls_row.addWidget(labelled("Show", self._view_select))
        for mode, label in VIEW_LABELS.items():
            self._view_select.addItem(label, mode)
        self._view_select.currentIndexChanged.connect(self._on_view_selected)
        controls_row.addWidget(self._view_select)
        controls_row.addStretch()

        self._delete_btn = QPushButton("Delete Selected")
        self._delete_btn.setEnabled(False)
        self._delete_btn.clicked.connect(self._delete_selected)
        controls_row.addWidget(self._delete_btn)

        self._compare_btn = QPushButton("Compare Selected")
        self._compare_btn.setEnabled(False)
        self._compare_btn.setToolTip("Select at least 2 test runs to compare results side-by-side")
        self._compare_btn.clicked.connect(self._compare_selected)
        controls_row.addWidget(self._compare_btn)

        layout.addWidget(summary_group)

        splitter = QSplitter(Qt.Orientation.Vertical)

        top_widget = QWidget()
        top_layout = QVBoxLayout(top_widget)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(0)

        self._context_table = data_table("Setups", ["BIOS", "CO Profile", "PBO Scalar", "Runs", "Best Result", "Notes"])
        self._context_table.setAlternatingRowColors(True)
        self._context_table.verticalHeader().setVisible(False)
        self._context_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._context_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._context_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._context_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._context_table.customContextMenuRequested.connect(self._show_context_table_menu)
        self._context_table.selectionModel().selectionChanged.connect(self._on_context_selected)
        self._context_table.clicked.connect(lambda: self._on_context_selected())
        self._context_table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._context_table.setMaximumHeight(200)
        top_layout.addWidget(self._context_table)

        self._runs_table = data_table(STRESS_TESTS, RUN_COLUMNS)
        self._runs_table.setSortingEnabled(True)
        self._runs_table.setAlternatingRowColors(True)
        self._runs_table.verticalHeader().setVisible(False)
        self._runs_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._runs_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._runs_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._runs_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._runs_table.customContextMenuRequested.connect(self._show_context_menu)
        self._runs_table.selectionModel().selectionChanged.connect(self._on_run_selection_changed)
        top_layout.addWidget(self._runs_table)

        splitter.addWidget(top_widget)

        self._detail_widget = QWidget()
        detail_layout = QVBoxLayout(self._detail_widget)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(2)

        self._detail_info = WholeLine("Select a run to view details")
        self._detail_info.setFont(font_mono(9))
        wear(self._detail_info, "color: $COLOR_MUTED; padding: 2px;")
        detail_layout.addWidget(self._detail_info)

        self._tuner_actions_row = QWidget()
        tuner_actions_layout = QHBoxLayout(self._tuner_actions_row)
        tuner_actions_layout.setContentsMargins(0, 0, 0, 0)
        self._load_co_btn = QPushButton("Load these values into Curve-Tuner")
        self._load_co_btn.setToolTip("Fills the Curve-Tuner tab's Value to set column; nothing is written")
        self._load_co_btn.clicked.connect(self._on_load_co_profile)
        tuner_actions_layout.addWidget(self._load_co_btn)
        tuner_actions_layout.addStretch()
        self._tuner_actions_row.setVisible(False)
        detail_layout.addWidget(self._tuner_actions_row)

        self._core_results_table = data_table(
            "Results per core",
            ["Core", "CCD", "Cycle", "Result", "Duration", "Peak MHz", "Max C", "Vcore Range", "Error"],
        )
        self._core_results_table.verticalHeader().setVisible(False)
        self._core_results_table.setAlternatingRowColors(True)
        self._core_results_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._core_results_table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._core_results_table.setMaximumHeight(300)
        detail_layout.addWidget(self._core_results_table)

        self._events_log = QPlainTextEdit()
        self._events_log.setAccessibleName("Events")
        self._events_log.setReadOnly(True)
        self._events_log.setPlaceholderText("Select a run or session to view per-core results, events, and logs")
        self._events_log.setFont(font_mono(9))
        detail_layout.addWidget(self._events_log)

        splitter.addWidget(self._detail_widget)
        self._detail_widget.setVisible(False)

        self._splitter = splitter
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)  # equivalent-mutant: the handler of a plain widget does nothing
        self.refresh()

    @Slot()
    def _on_view_selected(self) -> None:
        self._view_mode = self._view_select.currentData()
        self._apply_view_mode()

    def _update_toggle_labels(self) -> None:
        count = len(self._tuner_sessions)
        label = VIEW_LABELS[self.VIEW_TUNER]
        self._view_select.setItemText(
            self._view_select.findData(self.VIEW_TUNER), f"{label} ({count})" if count else label
        )
        self._view_select.blockSignals(True)
        self._view_select.setCurrentIndex(self._view_select.findData(self._view_mode))
        self._view_select.blockSignals(False)

    def _apply_view_mode(self) -> None:
        self._fill(None, [])

    def _fill(self, setups: list[int | None] | None, chosen: list[int]) -> None:
        """Read History again and show it in this view, with this setup and these runs or sessions chosen where they
        are still there; without a word on the setup, the first one. They are known by their ids: a row holds another
        run once one is added or goes."""
        self._update_toggle_labels()

        if self._db:
            self._reload_data()
            self._update_summary()

        place = self._events_log.verticalScrollBar().value()
        self._context_table.setVisible(self._view_mode == self.VIEW_GROUPED)
        with QSignalBlocker(self._context_table.selectionModel()), QSignalBlocker(self._runs_table.selectionModel()):
            if self._view_mode == self.VIEW_TUNER:
                self._populate_tuner_sessions(chosen)
            elif self._view_mode == self.VIEW_ALL:
                self._populate_runs_table(self._runs, chosen)
            else:
                self._populate_context_table(setups)
                self._populate_runs_table(self._runs_of_the_setup(), chosen)
        self._on_run_selection_changed()
        if len(self._selected_run_rows()) > 1:
            self._show_runs(self._detailed)
        if self._selected_ids() == chosen:
            self._events_log.verticalScrollBar().setValue(place)

    @Slot()
    def refresh(self) -> None:
        if not self._db:
            return

        if self._initial_load:
            self._initial_load = False
            self._reload_data()
            if self._tuner_sessions:
                self._view_mode = self.VIEW_TUNER
            self._update_summary()
            self._apply_view_mode()
            return

        self._refresh_preserve_context()

    def _refresh_preserve_context(self) -> None:
        """Refresh the data and keep the setup, the runs or sessions and the detail that are selected."""
        listed = self._context_table.rowCount() > 0
        self._fill(self._selected_setups() if listed else None, self._selected_ids())

    def _reload_data(self) -> None:
        self._runs = self._db.list_runs()
        self._contexts = self._db.list_contexts()

        self._context_runs.clear()
        for run in self._runs:
            self._context_runs.setdefault(run.context_id, []).append(run)

        self._tuner_sessions = self._load_tuner_sessions()

    def _update_summary(self) -> None:
        if self._view_mode == self.VIEW_TUNER:
            driver = running_driver() is not None
            counts = Counter(shown_status(s.status, driver) for s in self._tuner_sessions)
            self._total_label.setText(f"Tuning sessions: {counts.total()}")
        else:
            counts = Counter(self._db.get_status_counts() if self._db else {})
            self._total_label.setText(f"Stress test runs: {counts.total()}")
        write_html(self._counts_label, counts_html(counts))
        self._update_toggle_labels()

    def _populate_context_table(self, chosen: list[int | None] | None) -> None:
        ungrouped = self._context_runs.get(None, [])
        row_count = len(self._contexts) + (1 if ungrouped else 0)
        self._context_table.setRowCount(row_count)

        bios_changed_set = {
            i
            for i, newer in enumerate(self._contexts)
            if bios_change_judged(
                last_recorded_bios(older.bios_version for older in self._contexts[i + 1 :]), newer.bios_version
            )
        }

        row = 0

        for idx, ctx in enumerate(self._contexts):
            runs = self._context_runs.get(ctx.id, [])
            co_summary = _co_summary(ctx.co_offsets_json)
            scalar_str = f"{ctx.pbo_scalar:.1f}" if ctx.pbo_scalar is not None else "-"
            boost = [] if ctx.boost_limit_mhz is None else [f"Boost limit {ctx.boost_limit_mhz} MHz"]
            limits = ", ".join([*boost, *(f"{name} {shown}" for name, shown in _power_limits(ctx))])
            if told_apart_by_less(ctx):
                limits = f"{limits}\nIts runs were not told apart by PBO scalar, boost limit or Curve Shaper".strip()
            best = _best_result(runs)

            bios_changed = idx in bios_changed_set

            bios_text = ctx.bios_version or "-"
            if bios_changed:
                bios_text += " *"

            items = [
                (bios_text, Qt.AlignmentFlag.AlignCenter),
                (co_summary, Qt.AlignmentFlag.AlignLeft),
                (scalar_str, Qt.AlignmentFlag.AlignCenter),
                (str(len(runs)), Qt.AlignmentFlag.AlignCenter),
                (best, Qt.AlignmentFlag.AlignCenter),
                (ctx.notes or "", Qt.AlignmentFlag.AlignLeft),
            ]

            has_failures = any(r.cores_failed > 0 for r in runs if r.status in WITH_RESULT)
            all_pass = any(r.status == "completed" and 0 < r.total_cores == r.cores_passed for r in runs)
            row_color = (
                "COLOR_FAIL"
                if has_failures and not all_pass
                else ("COLOR_WARN" if has_failures else ("COLOR_PASS" if all_pass else "COLOR_MUTED"))
            )

            for col, (text, align) in enumerate(items):
                cell = _item(str(text), align)
                cell.setToolTip(limits)
                self._context_table.setItem(row, col, cell)
            tint(self._context_table.item(row, 4), row_color)
            first = self._context_table.item(row, 0)
            first.setData(Qt.ItemDataRole.UserRole, ctx.id)
            if bios_changed:
                tint(first, "COLOR_WARN")
                first.setToolTip("BIOS version changed from previous context")
            row += 1

        if ungrouped:
            items = [
                ("-", Qt.AlignmentFlag.AlignCenter),
                ("(no context)", Qt.AlignmentFlag.AlignLeft),
                ("-", Qt.AlignmentFlag.AlignCenter),
                (str(len(ungrouped)), Qt.AlignmentFlag.AlignCenter),
                (_best_result(ungrouped), Qt.AlignmentFlag.AlignCenter),
                ("Setup not recorded", Qt.AlignmentFlag.AlignLeft),
            ]
            for col, (text, align) in enumerate(items):
                cell = _item(str(text), align)
                tint(cell, "COLOR_MUTED")
                self._context_table.setItem(row, col, cell)

        fit_columns(self._context_table, 1, 5)
        setups = [*(ctx.id for ctx in self._contexts), None]
        self._context_table.clearSelection()
        for row in [row for row, setup in enumerate(setups) if chosen is None or setup in chosen][:1]:
            self._context_table.selectRow(row)
        self._auto_size_context_table()

    def _auto_size_context_table(self) -> None:
        """Set context table max height to fit its content."""
        rc = self._context_table.rowCount()
        if rc == 0:
            self._context_table.setMaximumHeight(0)
            return
        row_h = self._context_table.rowHeight(0)
        if row_h < 10:
            row_h = 30
        header_h = self._context_table.horizontalHeader().height()
        if header_h < 10:
            header_h = 26
        self._context_table.setMaximumHeight(min(header_h + row_h * rc + 6, 200))

    def _auto_size_core_results_table(self, ends_in_text: bool) -> None:
        """Fit the columns and the height of the core results to the rows just filled, a first row always whole beside a
        scroll bar. A column left to fit itself is measured over all rows for every cell that is set. A last column of
        text also takes the width that is left, which fitting all of them takes away, so it is given after."""
        header = self._core_results_table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(-1)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._core_results_table.resizeColumnsToContents()
        header.setStretchLastSection(ends_in_text)
        rc = self._core_results_table.rowCount()
        if rc == 0:
            self._core_results_table.setFixedHeight(0)
            return
        row_h = self._core_results_table.rowHeight(0)
        if row_h < 10:
            row_h = 30
        around = header.sizeHint().height() + 6 + self._core_results_table.horizontalScrollBar().sizeHint().height()
        self._core_results_table.setMinimumHeight(around + row_h)
        self._core_results_table.setMaximumHeight(min(around + row_h * rc, 300))

    @Slot()
    def _on_context_selected(self) -> None:
        with QSignalBlocker(self._runs_table.selectionModel()):
            self._populate_runs_table(self._runs_of_the_setup(), [])
        self._on_run_selection_changed()

    def _selected_setups(self) -> list[int | None]:
        """The id of the selected setup, None for the runs that recorded none; empty with no row selected."""
        rows = self._context_table.selectionModel().selectedRows()
        return [self._context_table.item(index.row(), 0).data(Qt.ItemDataRole.UserRole) for index in rows]

    def _runs_of_the_setup(self) -> list[RunRecord]:
        return [run for setup in self._selected_setups() for run in self._context_runs.get(setup, [])]

    @Slot()
    def _show_context_table_menu(self, pos) -> None:
        rows = sorted({idx.row() for idx in self._context_table.selectionModel().selectedRows()})
        if not rows or rows[0] >= len(self._contexts):
            return

        ctx = self._contexts[rows[0]]
        menu = QMenu(self)
        menu.addAction("Add Note...", lambda: self._add_context_note(ctx))
        menu.exec(self._context_table.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _add_context_note(self, ctx: TuningContextRecord) -> None:
        if not self._db or ctx.id is None:
            return
        text, ok = QInputDialog.getText(self, "Context Note", "Note:", text=ctx.notes or "")
        if ok:
            self._db.update_context_notes(ctx.id, text)
            self._refresh_preserve_context()

    def _populate_runs_table(self, runs: list[RunRecord], chosen: Collection[int] = ()) -> None:
        self._displayed_runs = runs
        self._runs_table.setSortingEnabled(False)

        self._runs_table.setAccessibleName(STRESS_TESTS)
        self._runs_table.setHorizontalHeaderLabels(RUN_COLUMNS)

        self._runs_table.setRowCount(len(runs))
        for row, run in enumerate(runs):
            date_str = format_local(run.started_at)
            result_str, told = _result_of(run)
            dur_str = duration_str(run.total_seconds) if run.total_seconds > 0 else ""
            cores_str = str(run.total_cores) if run.total_cores else ""
            bios_str = run.bios_version if hasattr(run, "bios_version") and run.bios_version else ""

            mode = _named(run)[1] or "-"
            status = run.status.capitalize()

            items = [
                (date_str, Qt.AlignmentFlag.AlignLeft, run.started_at),
                (run.backend, Qt.AlignmentFlag.AlignCenter, run.backend),
                (mode, Qt.AlignmentFlag.AlignCenter, mode),
                (result_str, Qt.AlignmentFlag.AlignCenter, _rank(run)),
                (dur_str, Qt.AlignmentFlag.AlignCenter, run.total_seconds),
                (status, Qt.AlignmentFlag.AlignCenter, status),
                (cores_str, Qt.AlignmentFlag.AlignCenter, run.total_cores),
                (bios_str, Qt.AlignmentFlag.AlignCenter, bios_str),
            ]

            status_color = STATUS_COLORS.get(run.status, "COLOR_MUTED")

            for col, (text, align, order) in enumerate(items):
                item = _Sorted(text, align, order)
                if col == 5:
                    tint(item, status_color)
                elif result_str and run.cores_failed > 0:
                    tint(item, "COLOR_FAIL")
                elif col == 3 and result_str and run.cores_passed < run.total_cores:
                    tint(item, "COLOR_WARN")
                self._runs_table.setItem(row, col, item)
            self._runs_table.item(row, 0).setData(Qt.ItemDataRole.UserRole, row)
            self._runs_table.item(row, 3).setToolTip(told)

        self._select_only([row for row, run in enumerate(runs) if run.id in chosen])
        self._runs_table.setSortingEnabled(True)
        fit_columns(self._runs_table, 7)

    def _select_only(self, rows: list[int]) -> None:
        """Select these rows of the list just filled, before a sort moves them."""
        selection, flags = self._runs_table.selectionModel(), QItemSelectionModel.SelectionFlag
        selection.clear()
        for row in rows:
            selection.setCurrentIndex(self._runs_table.model().index(row, 0), flags.Select | flags.Rows)

    @Slot()
    def _on_run_selection_changed(self) -> None:
        rows = self._selected_run_rows()

        if self._view_mode == self.VIEW_TUNER:
            self._delete_btn.setEnabled(len(rows) >= 1)
            self._compare_btn.setEnabled(False)
            if len(rows) == 1 and rows[0] < len(self._tuner_sessions):
                self._show_tuner_session_detail(self._tuner_sessions[rows[0]])
            else:
                self._selected_tuner_session = None
                self._clear_detail()
            return

        setups = self._selected_setups() if self._view_mode == self.VIEW_GROUPED else []
        self._delete_btn.setEnabled(len(rows) >= 1 or any(setup is not None for setup in setups))
        self._compare_btn.setEnabled(len(rows) >= 2)

        displayed = getattr(self, "_displayed_runs", self._runs)
        if len(rows) == 1 and rows[0] < len(displayed):
            self._show_run_detail(displayed[rows[0]])
        elif len(rows) == 0:
            self._clear_detail()

    def _selected_run_rows(self) -> list[int]:
        indices: set[int] = set()
        for idx in self._runs_table.selectionModel().selectedRows():
            item = self._runs_table.item(idx.row(), 0)
            data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
            indices.add(int(data) if data is not None else idx.row())
        return sorted(indices)

    def _selected_ids(self) -> list[int]:
        listed = self._tuner_sessions if self._view_mode == self.VIEW_TUNER else self._displayed_runs
        return [listed[row].id for row in self._selected_run_rows() if row < len(listed)]

    def _show_runs(self, ids: list[int]) -> None:
        """Show what History holds now of one run, or of more side by side."""
        runs = [run for run in self._displayed_runs if run.id in ids]
        if len(runs) > 1:
            self._show_comparison(runs)
        elif runs:
            self._show_run_detail(runs[0])
        else:
            self._clear_detail()

    def _show_run_detail(self, run: RunRecord) -> None:
        if not self._db or run.id is None:
            return

        self._detailed = [run.id]
        self._selected_tuner_session = None
        self._tuner_actions_row.setVisible(False)
        self._expand_detail()

        info_parts = [
            *([SESSION_STATUS_LABELS[run.status]] if run.status == SETUP_CHANGED else []),
            run.cpu_model,
            " / ".join(filter(None, _named(run))),
            f"{run.seconds_per_core}s/core",
            f"{run.cycle_count} cycle(s)",
        ]
        if run.bios_version:
            info_parts.append(f"BIOS {run.bios_version}")
        if run.variable_load:
            info_parts.append("variable-load")
        if run.idle_stability_test > 0:
            info_parts.append(f"idle-test={run.idle_stability_test:.0f}s")
        self._detail_info.setText("  |  ".join(info_parts))
        wear(self._detail_info, "color: $COLOR_TEXT_DIM; padding: 2px;")

        results = self._db.get_core_results(run.id)
        self._core_results_table.setColumnCount(9)
        self._core_results_table.setHorizontalHeaderLabels(
            ["Core", "CCD", "Cycle", "Result", "Duration", "Peak MHz", "Max C", "Vcore Range", "Error"]
        )
        self._core_results_table.setRowCount(len(results))
        for row, r in enumerate(results):
            vcore_str = ""
            if r.min_vcore_v is not None and r.max_vcore_v is not None:
                vcore_str = f"{r.min_vcore_v:.4f}-{r.max_vcore_v:.4f}V"

            result_text, result_color = _said(run, [r])

            row_items = [
                (str(r.core_id), Qt.AlignmentFlag.AlignCenter),
                (str(r.ccd) if r.ccd is not None else "-", Qt.AlignmentFlag.AlignCenter),
                (str(r.cycle + 1), Qt.AlignmentFlag.AlignCenter),
                (result_text, Qt.AlignmentFlag.AlignCenter),
                (duration_str(r.elapsed_seconds), Qt.AlignmentFlag.AlignCenter),
                (f"{r.peak_freq_mhz:.0f}" if r.peak_freq_mhz else "-", Qt.AlignmentFlag.AlignCenter),
                (f"{r.max_temp_c:.1f}" if r.max_temp_c else "-", Qt.AlignmentFlag.AlignCenter),
                (vcore_str or "-", Qt.AlignmentFlag.AlignCenter),
                (r.error_message or "-", Qt.AlignmentFlag.AlignLeft),
            ]
            for col, (text, align) in enumerate(row_items):
                cell = _item(text, align)
                if col == 3:
                    tint(cell, result_color)
                elif r.passed is False:
                    tint(cell, "COLOR_FAIL")
                if col == 8 and r.error_message:
                    cell.setToolTip(r.error_message)
                self._core_results_table.setItem(row, col, cell)

        self._auto_size_core_results_table(ends_in_text=True)

        lines: list[str] = []

        if run.context_id and self._db:
            ctx = self._db.get_context(run.context_id)
            if ctx:
                lines.append("── Tuning Context ──")
                if ctx.bios_version:
                    lines.append(f"  BIOS: {ctx.bios_version}")
                co_summary = _co_summary(ctx.co_offsets_json)
                if co_summary != "none":
                    lines.append(f"  CO:   {co_summary}")
                    offsets = _co_offsets(ctx.co_offsets_json)
                    if offsets:
                        try:
                            ordered = sorted(offsets, key=int)
                        except ValueError:
                            ordered = sorted(offsets, key=str)
                        for core_id in ordered:
                            lines.append(f"         Core {core_id}: {offsets[core_id]}")
                if ctx.pbo_scalar is not None:
                    lines.append(f"  PBO Scalar: {ctx.pbo_scalar:.1f}")
                if ctx.boost_limit_mhz is not None:
                    lines.append(f"  Boost Limit: {ctx.boost_limit_mhz} MHz")
                lines += [f"  {name}: {shown}" for name, shown in _power_limits(ctx)]
                if ctx.notes:
                    lines.append(f"  Notes: {ctx.notes}")
                lines.append("")

        events = self._db.get_events(run.id)
        if events:
            lines.append("── Events ──")
            lines += [f"{format_local(event.timestamp)}  {_event_words(event)}" for event in events]

        samples = self._db.get_telemetry(run.id)
        if samples:
            if lines:
                lines.append("")
            lines.append("── Telemetry Summary ──")
            lines.append(f"Total samples: {len(samples)}")

            per_core: dict[int, list] = {}
            for s in samples:
                per_core.setdefault(s.core_id, []).append(s)
            for cid in sorted(per_core):
                core_samples = per_core[cid]
                freqs = [s.freq_mhz for s in core_samples if s.freq_mhz]
                eff_maxes = [s.effective_max_mhz for s in core_samples if s.effective_max_mhz]
                stretches = [
                    pct
                    for s in core_samples
                    if (pct := stretch_pct(s.pm_clock_mhz, s.pm_effective_mhz, s.pm_c0_pct)) is not None
                ]
                temps = [s.temp_c for s in core_samples if s.temp_c]
                vcores = [s.vcore_v for s in core_samples if s.vcore_v]
                parts = [f"  Core {cid}: {len(core_samples)} samples"]
                if freqs:
                    parts.append(f"    Freq: {min(freqs):.0f}-{max(freqs):.0f} MHz")
                if eff_maxes:
                    parts.append(f"    Boost ceiling: {max(eff_maxes):.0f} MHz")
                if stretches:
                    peak, middle, loaded = max(stretches), statistics.median(stretches), len(stretches)
                    parts.append(
                        f"    Clock stretch: peak {peak:.1f}% (median {middle:.1f}%) over {loaded} loaded samples"
                    )
                if temps:
                    parts.append(f"    Temp: {min(temps):.1f}-{max(temps):.1f} C")
                if vcores:
                    parts.append(f"    Vcore: {min(vcores):.4f}-{max(vcores):.4f}V")
                lines.append("\n".join(parts))

        if not lines:
            lines.append("No events or telemetry recorded.")

        lines.append("")
        lines.append("── Settings Snapshot ──")
        try:
            settings = json.loads(run.settings_json)
            lines.append(json.dumps(settings, indent=2))
        except json.JSONDecodeError, TypeError:
            lines.append(run.settings_json)

        self._events_log.setPlainText("\n".join(lines))

    def _load_tuner_sessions(self) -> list[MachineSessionRecord]:
        if not self._db:
            return []
        return self._db.list_machine_sessions()

    def _progress(self, sess: MachineSessionRecord) -> tuple[int, int, str | None]:
        """How many of the session's cores are proven, how many it has, and why that could not be read."""
        stored, unread = read_stored(self._db, sess.id)
        cores = () if stored is None else stored.cores
        return sum(record.phase is Phase.PROVEN for record in cores), len(cores), unread

    def _populate_tuner_sessions(self, chosen: Collection[int] = ()) -> None:
        sessions = self._tuner_sessions
        self._runs_table.setSortingEnabled(False)
        self._runs_table.setAccessibleName(VIEW_LABELS[self.VIEW_TUNER])
        self._runs_table.setHorizontalHeaderLabels(SESSION_COLUMNS)

        self._runs_table.setRowCount(len(sessions))
        driver = running_driver() is not None
        for row, sess in enumerate(sessions):
            if not self._db:
                continue

            proven, cores, unreadable = self._progress(sess)
            shown = shown_status(sess.status, driver)
            status, cpu, bios = SESSION_STATUS_LABELS.get(shown, shown), sess.cpu_model or "-", sess.bios_version or "-"
            lasted = span_seconds(sess.created_at, sess.updated_at)

            items = [
                (str(sess.id), Qt.AlignmentFlag.AlignCenter, sess.id),
                (format_local(sess.created_at), Qt.AlignmentFlag.AlignLeft, sess.created_at),
                (status, Qt.AlignmentFlag.AlignCenter, status),
                (cpu, Qt.AlignmentFlag.AlignLeft, cpu),
                (str(cores) if unreadable is None else "?", Qt.AlignmentFlag.AlignCenter, cores),
                (
                    f"{proven}/{cores}" if unreadable is None else "unreadable",
                    Qt.AlignmentFlag.AlignCenter,
                    proven / cores if cores else -1.0,
                ),
                (duration_str(lasted), Qt.AlignmentFlag.AlignCenter, lasted),
                (bios, Qt.AlignmentFlag.AlignCenter, bios),
            ]

            for col, (text, align, order) in enumerate(items):
                self._runs_table.setItem(row, col, _Sorted(text, align, order))
            self._runs_table.item(row, 0).setData(Qt.ItemDataRole.UserRole, row)
            tint(self._runs_table.item(row, 2), STATUS_COLORS.get(shown, "COLOR_MUTED"))
            if unreadable is not None:
                tint(self._runs_table.item(row, 5), "COLOR_FAIL")
                self._runs_table.item(row, 5).setToolTip(unreadable)
            elif proven == cores:
                tint(self._runs_table.item(row, 5), "COLOR_PASS")

        newest = [0]
        self._select_only([row for row, sess in enumerate(sessions) if sess.id in chosen] or newest)
        self._runs_table.setSortingEnabled(True)
        fit_columns(self._runs_table, 3, 7)

    def _show_tuner_session_detail(self, sess: MachineSessionRecord) -> None:
        if not self._db:
            return
        self._selected_tuner_session = sess
        self._tuner_actions_row.setVisible(True)
        self._expand_detail()
        saved, unread = read_stored(self._db, sess.id)
        if saved is None:
            self._load_co_btn.setEnabled(False)
            self._detail_info.setText(unread)
            wear(self._detail_info, "color: $COLOR_FAIL; padding: 2px;")
            self._core_results_table.setRowCount(0)
            self._auto_size_core_results_table(ends_in_text=False)
            self._events_log.setPlainText(unread)
            return
        self._load_co_btn.setEnabled(sess.status == "completed")
        cfg = saved.config
        info = [
            f"Session {sess.id}",
            sess.cpu_model or "Unknown CPU",
            f"{ORDER_LABELS[cfg.method]}, deepest offset {cfg.max_offset}, {cfg.k_1t} and {cfg.k_2t} passes to prove",
        ]
        if sess.parent_session_id is not None:
            info.append(f"{ORIGINS.get(sess.origin, sess.origin)} session {sess.parent_session_id}")
        if saved.shaper:
            info.append(f"Curve Shaper {table_words(saved.shaper)}")
        if sess.bios_version:
            info.append(f"BIOS {sess.bios_version}")
        info.append("power at start: " + (power_text(saved.power) or "none recorded"))
        self._detail_info.setText("  |  ".join(info))
        wear(self._detail_info, "color: $COLOR_TEXT_DIM; padding: 2px;")
        tests = self._db.list_tuner_tests(sess.id)
        boot, driver = kernel.read_boot_id(), running_driver() is not None
        peaks: dict[int, float] = {}
        for found in own_peaks(tests):
            peaks[found["core"]] = max(found["mhz"], peaks.get(found["core"], found["mhz"]))
        per_core: dict[int, list[dict]] = {}
        for test in tests:
            if test["stage"] in ONE_CORE_STAGES:
                per_core.setdefault(test["core"], []).append(test)
        headers = ["Core", "Phase", "Value", "Failed at", "Tests", "Last result", "Peak MHz", "Final value"]
        self._core_results_table.setColumnCount(len(headers))
        self._core_results_table.setHorizontalHeaderLabels(headers)
        self._core_results_table.setRowCount(len(saved.cores))
        for row, record in enumerate(saved.cores):
            own = per_core.get(record.core, [])
            last = next((verdict_text(test["verdict"]) for test in reversed(own) if test["verdict"]), "-")
            texts = (
                str(record.core),
                tuner_phase_label(record.phase),
                str(record.value),
                "-" if record.fb is None else str(record.fb),
                str(len(own)),
                last,
                f"{peaks[record.core]:.0f}" if record.core in peaks else "-",
                str(cfg.kept(record.value)) if sess.status == "completed" else "-",
            )
            for column, text in enumerate(texts):
                self._core_results_table.setItem(row, column, _item(text, Qt.AlignmentFlag.AlignCenter))
        self._auto_size_core_results_table(ends_in_text=False)
        setup = [f"  {FACT_NAMES.get(key, key)}: {value}" for key, value in saved.setup]
        single = sum(len(own) for own in per_core.values())
        lines = ["-- Settings --", *settings_lines(cfg), "", "-- Setup --", *setup, ""]
        lines.append(f"-- Tests: {single} single-core, {len(tests) - single} all-core or group --")
        lines += [
            f"  {format_local(test['started_at'])}  {tested(test)}: "
            + (ended_text(test) if test["verdict"] else open_test_text(test, test is tests[-1], boot, driver))
            + (f"  {test['detail']}" if test["detail"] else "")
            + (coverage_text(test["coverage_json"], test["core"]) if test["stage"] in ONE_CORE_STAGES else "")
            for test in tests
        ]
        lines += ["", "-- Events --"]
        lines += [
            f"  {format_local(event['timestamp'])}  {event_text(event['severity'], event['message'])}"
            for event in self._db.get_tuner_events(sess.id)
        ]
        lines += ["", "-- Boots --"]
        lines += [
            f"  {boot['boot_id']}  first seen {format_local(boot['first_seen'])}  BIOS {boot['bios_version']}"
            for boot in self._db.session_boots(sess.id)
        ]
        lines += ["", "-- Highest clock per core and range, every session --"]
        lines += [
            f"  core {row['core']}: {row['mhz']:.0f} MHz with the scaling maximum at "
            + ("unknown" if row["cap_mhz"] is None else f"{row['cap_mhz']:.0f} MHz")
            + f", boost {row['boost'] if row['boost'] is not None else 'unknown'}"
            for row in own_peaks(self._db.list_every_tuner_test())
        ]
        self._events_log.setPlainText("\n".join(lines))

    @Slot()
    def _on_load_co_profile(self) -> None:
        """Load the selected tuner session's CO, and the Curve Shaper it was proven with, into the Curve-Tuner tab."""
        if not self._db or self._selected_tuner_session is None:
            return
        session_id = self._selected_tuner_session.id
        saved, unread = read_stored(self._db, session_id)
        if saved is None:
            self._load_co_btn.setEnabled(False)
            self._detail_info.setText(unread)
            wear(self._detail_info, "color: $COLOR_FAIL; padding: 2px;")
            return
        self.load_profile_requested.emit({record.core: saved.config.kept(record.value) for record in saved.cores})
        table = tuple(margins for _, margins in saved.shaper) or shaper_table(dict(saved.setup).get(SHAPER))
        if table:
            self.load_shaper_requested.emit(table)

    def _expand_detail(self) -> None:
        """Show the detail section and split space evenly with the top.

        Only forces the 50/50 split when the pane was hidden — re-splitting on
        every selection would stomp the user's manual splitter adjustment.
        """
        if self._detail_widget.isVisible():
            return
        self._detail_widget.setVisible(True)
        total = sum(self._splitter.sizes())
        # before its first layout pass the splitter reports no size
        if total <= 0:
            total = max(self._splitter.height(), self.height(), 400)
        self._splitter.setSizes([total // 2, total - total // 2])

    def _clear_detail(self) -> None:
        self._detailed = []
        self._detail_info.setText("Select a run to view details")
        wear(self._detail_info, "color: $COLOR_MUTED; padding: 2px;")
        self._core_results_table.setRowCount(0)
        self._events_log.clear()
        self._tuner_actions_row.setVisible(False)
        self._selected_tuner_session = None
        self._detail_widget.setVisible(False)

    @Slot()
    def _show_context_menu(self, pos) -> None:
        if self._view_mode == self.VIEW_TUNER:
            return
        rows = self._selected_run_rows()
        if not rows:
            return

        # why: a run can end while the menu is open and move the rows, so each entry reads them when it is chosen
        menu = QMenu(self)
        if len(rows) == 1:
            menu.addAction("Export JSON...", lambda: self._export_each(self._export_json))
            menu.addAction("Export CSV...", lambda: self._export_each(self._export_csv))
            menu.addSeparator()
        elif len(rows) > 1:
            menu.addAction("Compare", self._compare_selected)
            menu.addAction("Export All as CSV...", lambda: self._export_bulk_csv(self._selected_run_rows()))
            menu.addSeparator()

        menu.addAction("Delete", lambda: self._delete_runs(self._selected_run_rows()))
        menu.exec(self._runs_table.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _export_each(self, export: Callable[[int], None]) -> None:
        for row in self._selected_run_rows():
            export(row)

    def _export_json(self, row: int) -> None:
        from corecycler.history.export import export_run_json_file

        displayed = getattr(self, "_displayed_runs", self._runs)
        if row >= len(displayed):
            return
        run = displayed[row]
        if not self._db or run.id is None:
            return

        path, _ = QFileDialog.getSaveFileName(self, "Export JSON", f"run_{run.id}.json", "JSON (*.json)")
        if path:
            dlg = _ExportOptionsDialog(self)
            accepted = dlg.exec() == QDialog.DialogCode.Accepted
            events, telemetry = dlg.include_events, dlg.include_telemetry
            dlg.deleteLater()
            if accepted:
                self._write_export(
                    export_run_json_file, run.id, path, include_events=events, include_telemetry=telemetry
                )

    def _export_csv(self, row: int) -> None:
        from corecycler.history.export import export_run_csv_file

        displayed = getattr(self, "_displayed_runs", self._runs)
        if row >= len(displayed):
            return
        run = displayed[row]
        if not self._db or run.id is None:
            return

        path, _ = QFileDialog.getSaveFileName(self, "Export CSV", f"run_{run.id}.csv", "CSV (*.csv)")
        if path:
            self._write_export(export_run_csv_file, run.id, path)

    def _export_bulk_csv(self, rows: list[int]) -> None:
        from corecycler.history.export import export_runs_bulk_csv_file

        if not self._db:
            return

        displayed = getattr(self, "_displayed_runs", self._runs)
        run_ids = [displayed[r].id for r in rows if r < len(displayed) and displayed[r].id is not None]
        path, _ = QFileDialog.getSaveFileName(self, "Export CSV", "runs_comparison.csv", "CSV (*.csv)")
        if path:
            self._write_export(export_runs_bulk_csv_file, run_ids, path)

    def _write_export(self, write: Callable[..., None], runs: int | list[int], path: str, **options: bool) -> None:
        try:
            write(self._db, runs, Path(path), **options)
        except OSError as exc:
            QMessageBox.warning(self, "Not exported", f"The file could not be written: {exc}")

    @Slot()
    def _delete_selected(self) -> None:
        if self._view_mode == self.VIEW_TUNER:
            rows = self._selected_run_rows()
            if rows:
                self._delete_tuner_sessions(rows)
            return

        if self._view_mode == self.VIEW_GROUPED:
            ctx_rows = sorted({idx.row() for idx in self._context_table.selectionModel().selectedRows()})
            if ctx_rows and not self._selected_run_rows():
                self._delete_contexts(ctx_rows)
                return

        rows = self._selected_run_rows()
        if rows:
            self._delete_runs(rows)

    def _delete_runs(self, rows: list[int]) -> None:
        if not self._db:
            return

        displayed = getattr(self, "_displayed_runs", self._runs)
        run_ids = []
        for row in rows:
            if row < len(displayed) and displayed[row].id is not None:
                run_ids.append(displayed[row].id)

        if not run_ids or self._still_recorded(run_ids):
            return

        reply = QMessageBox.question(
            self,
            "Delete Runs",
            f"Delete {len(run_ids)} run(s) and all associated data?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        for run_id in run_ids:
            self._db.delete_run(run_id)

        if self._db:
            self._db.delete_orphaned_contexts()

        self._refresh_preserve_context()

    def _delete_contexts(self, rows: list[int]) -> None:
        if not self._db:
            return
        setups = [self._contexts[row] for row in rows if row < len(self._contexts)]
        ctx_ids = [ctx.id for ctx in setups]
        if not ctx_ids:
            return
        held = [str(session) for cid in ctx_ids for session in self._db.context_sessions(cid)]
        if held:
            QMessageBox.warning(
                self,
                "Setup Holds Tuner Sessions",
                f"This setup holds tuning sessions {', '.join(held)}: delete those under Tuning sessions first.",
            )
            return

        runs = [run.id for cid in ctx_ids for run in self._db.list_runs_for_context(cid)]
        if self._still_recorded(runs):
            return

        named = "".join(f"\nBIOS {ctx.bios_version or '-'}, CO {_co_summary(ctx.co_offsets_json)}" for ctx in setups)
        reply = QMessageBox.question(
            self,
            "Delete Contexts",
            f"This will permanently delete {len(ctx_ids)} context(s) and ALL "
            f"{len(runs)} associated test run(s). This cannot be undone.{named}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        for ctx_id in ctx_ids:
            self._db.delete_context_cascade(ctx_id)

        self._refresh_preserve_context()

    def _still_recorded(self, run_ids: list[int]) -> bool:
        """Whether a window still records one of these runs, which is then said: deleted now, the rest of it would be
        lost. One that began before the test running now was left open, by a crash or a failed write, and goes like any
        other."""
        since = held_since(GUI_TOOL)
        listed = [run for run in map(self._db.get_run, run_ids) if run is not None and run.status == "running"]
        running = [run for run in listed if since is not None and datetime.fromisoformat(run.started_at) >= since]
        if not running:
            return False
        QMessageBox.warning(
            self,
            "Run Active",
            f"The run started {format_local(running[0].started_at)} is still being recorded: stop it before deleting.",
        )
        return True

    def _delete_tuner_sessions(self, rows: list[int]) -> None:
        if not self._db:
            return

        session_ids = []
        active = []
        driver = running_driver() is not None
        chosen = [self._tuner_sessions[row] for row in rows if row < len(self._tuner_sessions)]
        parents = {sess.parent_session_id: sess.id for sess in self._tuner_sessions if sess not in chosen}
        for sess in chosen:
            if sess.status == "running" and driver:
                active.append(sess.id)
            elif sess.id in parents:
                QMessageBox.warning(
                    self,
                    "Session Has a Successor",
                    f"Session {sess.id} carries on as session {parents[sess.id]}: delete that one first.",
                )
            else:
                session_ids.append(sess.id)

        if active:
            QMessageBox.warning(
                self,
                "Session Active",
                f"Session(s) {active} are mid-run: stop them in the Auto-Tuner tab before deleting.",
            )
        if not session_ids:
            return

        reply = QMessageBox.question(
            self,
            "Delete Tuner Sessions",
            f"Delete tuner session(s) {', '.join(map(str, session_ids))} and all associated data?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        for sid in session_ids:
            self._db.delete_tuner_session(sid)

        self._db.delete_orphaned_contexts()
        self._refresh_preserve_context()

    @Slot()
    def _compare_selected(self) -> None:
        chosen = self._selected_ids()
        if len(chosen) > 1 and self._db:
            self._show_runs(chosen)

    def _show_comparison(self, runs: list[RunRecord]) -> None:
        self._detailed = [run.id for run in runs]
        self._expand_detail()
        run_data = [(run, self._db.get_core_results(run.id)) for run in runs]
        sorted_cores = sorted({result.core_id for _, results in run_data for result in results})

        self._detail_info.setText(f"Comparing {len(run_data)} runs across {len(sorted_cores)} cores")
        wear(self._detail_info, "color: $COLOR_ACTIVE; padding: 2px;")

        col_headers = ["Core"]
        for run, _ in run_data:
            label = format_local(run.started_at).replace(" ", "\n") if run.started_at else f"Run {run.id}"
            said = SESSION_STATUS_LABELS[run.status] if run.status == SETUP_CHANGED else "Result"
            col_headers.extend([f"{label}\n{said}", f"{label}\nDuration"])

        self._core_results_table.setColumnCount(len(col_headers))
        self._core_results_table.setHorizontalHeaderLabels(col_headers)
        self._core_results_table.setRowCount(len(sorted_cores))

        for row_idx, core_id in enumerate(sorted_cores):
            self._core_results_table.setItem(row_idx, 0, _item(str(core_id), Qt.AlignmentFlag.AlignCenter))

            for run_idx, (run, results) in enumerate(run_data):
                rounds = [r for r in results if r.core_id == core_id]
                col_base = 1 + run_idx * 2

                if rounds:
                    result_text, color = _said(run, rounds)
                    result_item = _item(result_text, Qt.AlignmentFlag.AlignCenter)
                    tint(result_item, color)
                    dur_item = _item(duration_str(sum(r.elapsed_seconds for r in rounds)), Qt.AlignmentFlag.AlignCenter)
                else:
                    result_item = _item("-", Qt.AlignmentFlag.AlignCenter)
                    dur_item = _item("-", Qt.AlignmentFlag.AlignCenter)

                self._core_results_table.setItem(row_idx, col_base, result_item)
                self._core_results_table.setItem(row_idx, col_base + 1, dur_item)

        self._auto_size_core_results_table(ends_in_text=False)
        header = self._core_results_table.horizontalHeader()
        header.setMinimumSectionSize(max(header.sectionSize(column) for column in range(header.count())))
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)

        lines = ["── Run Comparison ──"]
        for run, _ in run_data:
            label = format_local(run.started_at) if run.started_at else f"Run {run.id}"
            said = _result_of(run)[0] or SESSION_STATUS_LABELS.get(run.status, run.status)
            named = "/".join(filter(None, _named(run)[:2]))
            lines.append(f"  {label}:  {named}  {said}  {duration_str(run.total_seconds)}")
        self._events_log.setPlainText("\n".join(lines))


class _Sorted(QTableWidgetItem):
    """A cell that its column sorts by a value of its own: by its text, 10m would come before 2m."""

    def __init__(self, text: str, alignment: Qt.AlignmentFlag, order: str | float | tuple[float, ...]) -> None:
        super().__init__(text)
        self.setTextAlignment(alignment | Qt.AlignmentFlag.AlignVCenter)
        self._order = order

    def __lt__(self, other: _Sorted) -> bool:
        return self._order < other._order


class _ExportOptionsDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Export Options")
        layout = QVBoxLayout(self)

        self._events_cb = QCheckBox("Include events log")
        self._events_cb.setChecked(True)
        layout.addWidget(self._events_cb)

        self._telemetry_cb = QCheckBox("Include telemetry samples")
        self._telemetry_cb.setChecked(False)
        layout.addWidget(self._telemetry_cb)

        btn_layout = QHBoxLayout()
        ok_btn = QPushButton("Export")
        ok_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addStretch()
        btn_layout.addWidget(ok_btn)
        btn_layout.addWidget(cancel_btn)
        layout.addLayout(btn_layout)

    @property
    def include_events(self) -> bool:
        return self._events_cb.isChecked()

    @property
    def include_telemetry(self) -> bool:
        return self._telemetry_cb.isChecked()


def _co_offsets(co_json: str) -> dict | None:
    """Parse a context's stored CO offsets: {} when no core's was read, None when the value is unreadable.

    The single parse for both the context table and the run detail: a stored
    value that is not a non-empty JSON object (a hand-edited row, a database
    merged from elsewhere) must degrade the display, never raise inside a slot.
    """
    try:
        offsets = json.loads(co_json)
    except json.JSONDecodeError, TypeError:
        return None
    return offsets if isinstance(offsets, dict) else None


def _co_summary(co_json: str) -> str:
    """Summarize CO offsets JSON for display in context table."""
    offsets = _co_offsets(co_json)
    if offsets is None:
        return "unreadable"
    if not offsets:
        return "not read"

    values = list(offsets.values())
    if all(v == values[0] for v in values):
        return f"all {values[0]}"

    try:
        return f"mixed [{min(values)}..{max(values)}]"
    except TypeError:
        return "mixed"


def _power_limits(ctx: TuningContextRecord) -> list[tuple[str, str]]:
    limits = (("PPT", ctx.ppt_limit_w, "W"), ("TDC", ctx.tdc_limit_a, "A"), ("EDC", ctx.edc_limit_a, "A"))
    return [(name, f"{value:g} {unit}") for name, value, unit in limits if value is not None]


WITH_RESULT = ("completed", ENDED_EARLY, "stopped")
VERDICT_COLORS: dict[bool | None, str] = {True: "COLOR_PASS", False: "COLOR_FAIL", None: "COLOR_WARN"}


def _result_of(run: RunRecord) -> tuple[str, str]:
    """How many of a run's cores passed, failed and got no verdict, in short and in words; "" twice for a run that has
    no result."""
    if run.status not in WITH_RESULT or not run.total_cores:
        return "", ""
    unjudged = run.total_cores - run.cores_passed - run.cores_failed
    short, told = f"{run.cores_passed}P/{run.cores_failed}F", f"{run.cores_passed} passed, {run.cores_failed} failed"
    return (f"{short}/{unjudged}?", f"{told}, {unjudged} without a verdict") if unjudged else (short, told)


def _rank(run: RunRecord) -> tuple[float, ...]:
    """Where a run's result stands from the best to the worst: fewest failed, fewest without a verdict, most passed.
    A run that has no result comes after all of them."""
    if _result_of(run) == ("", ""):
        return (math.inf,)
    return run.cores_failed, run.total_cores - run.cores_passed, -run.cores_passed


def _said(run: RunRecord, rounds: list[CoreResultRecord]) -> tuple[str, str]:
    """What a core's rounds say together, as a word and its colour, which judges nothing once the setup changed."""
    if run.status == "running" and rounds[-1].finished_at is None:
        return "...", "COLOR_ACTIVE"
    (verdict,) = core_verdicts(rounds).values()
    return VERDICT_WORDS[verdict], "COLOR_MUTED" if run.status == SETUP_CHANGED else VERDICT_COLORS[verdict]


def _best_result(runs: list[RunRecord]) -> str:
    """The best pass rate of the runs no one stopped, and of equal ones the run over the most cores."""
    ended = [r for r in runs if r.status in ("completed", ENDED_EARLY) and r.total_cores > 0]
    if not ended:
        return "-"
    best = max(ended, key=lambda r: (r.cores_passed / r.total_cores, r.total_cores))
    return f"{best.cores_passed}/{best.total_cores}"


def _named(run: RunRecord) -> tuple[str, str, str]:
    """A run's program, its instruction set and its FFT size, each "" where the program gives no choice of it, whatever
    the run stored. A program this build does not know keeps both."""
    if run.backend not in BACKEND_REGISTRY:
        return run.backend, run.stress_mode, run.fft_preset
    program = get_backend(run.backend)
    chosen = len(program.get_supported_modes()) > 1
    return run.backend, run.stress_mode if chosen else "", run.fft_preset if program.get_supported_fft_presets() else ""


def _event_words(event: EventRecord) -> str:
    match event.event_type:
        case "program":
            return f"Program: {event.message}"
        case "setup":
            return f"Setup: {event.message}"
        case "phase_change":
            core, _, phase = event.message.partition(" phase: ")
            return f"{core}: {scheduler_phase_label(phase)}"
    return event.message

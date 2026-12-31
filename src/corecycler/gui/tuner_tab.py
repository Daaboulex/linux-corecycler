"""Auto-Tuner tab: starts the tuner driver and follows its session in the history database."""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from corecycler.cli import EXIT_ASKS, EXIT_LOCKED, EXIT_MEANINGS, EXIT_REFUSED
from corecycler.config import tools
from corecycler.config.paths import atomic_write, child_environment, data_dir, hand_back
from corecycler.engine import detector as kernel
from corecycler.gui.smu_tab import SHAPER_POINTS
from corecycler.gui.style import (
    SESSION_STATUS_LABELS,
    button_qss,
    event_text,
    pause_text,
    power_text,
    shown_status,
    stage_label,
    tuner_phase_label,
    wear,
)
from corecycler.gui.tool_prompt import ensure_tool
from corecycler.gui.widgets import add_setting, copyable, data_table, note, setting_grid, spoken
from corecycler.history.timefmt import format_local
from corecycler.monitor.frequency import cpu_ranges, read_power_state
from corecycler.monitor.power_profile import power_profile
from corecycler.smu.writer_lock import running_driver
from corecycler.tuner.live import ONE_CORE_STAGES, SPLIT_LEFT_AT_ZERO, config_to_json, read_stored, split_of
from corecycler.tuner.live_hw import MODULE_COMMAND, sched_ext_note
from corecycler.tuner.machine.types import (
    HELD_STATUSES,
    KNOB_FLOOR,
    MachineConfig,
    Mode,
    PauseReason,
    Phase,
    Split,
    Stage,
    Stored,
)
from corecycler.tuner.orders import Method, default_method, order_problem
from corecycler.tuner.stages import REST_MARGIN_C, WARM_HOLD

if TYPE_CHECKING:
    from corecycler.engine.topology import CPUTopology
    from corecycler.history.db import HistoryDB

log = logging.getLogger(__name__)

DEGREES = "°C"
SHOWN = "Shown"
KNOB_TEXT: dict[str, dict[str, tuple[str, str, str]]] = {
    SHOWN: {
        "max_offset": (
            "Deepest offset to try",
            "counts",
            "The most negative Curve Optimizer value the search may reach. Each core settles at its own"
            " stable value on the way.",
        ),
        "safety_margin": (
            "Safety margin",
            "counts",
            "When a session completes, each core is set this many counts milder than the value that passed, since a"
            " value can pass every test and still fail now and then. 0 sets the values that passed.",
        ),
        "thermal_limit_c": (
            "Temperature limit",
            DEGREES,
            "A test stops when the CPU reaches this, or its own maximum if that is lower, cools down and"
            " repeats the same value.",
        ),
        "memory": (
            "Memory test",
            "",
            "After the CPU stages, each core runs stressapptest. Skipped, with the reason, when memory is short.",
        ),
        "soak": ("Idle watch", "", "At the end the machine sits without load while the kernel log is watched."),
        "endurance": ("Endurance", "", "A long extra run of mixed all-core loads after the main stages."),
    },
    "Search, one core at a time": {
        "coarse_step": ("Coarse step", "counts", "How far each step of the first, quick search moves."),
        "fine_step": ("Fine step", "counts", "How far each step moves once the quick search has found the edge."),
        "k_1t": (
            "Passes to prove, one thread",
            "passes",
            "Clean tests a value needs with one thread busy before it counts as stable.",
        ),
        "k_2t": ("Passes to prove, two threads", "passes", "The same with both threads of the core busy."),
        "test_seconds_1t": ("Test length, one thread", "s", "How long each one-thread test runs."),
        "test_seconds_2t": ("Test length, two threads", "s", "How long each two-thread test runs."),
        "walk_budget_s": (
            "Search time limit per core",
            "s",
            "When a core has searched this long, the search stops and proves the best value found so far.",
        ),
        "wait_between_cores_s": (
            "Pause between cores",
            "s",
            "Rest before the next core's test, so the last test's heat does not carry over.",
        ),
    },
    "All-core stages": {
        "hot_seconds": ("Hot test length", "s", "Every core at once under the heaviest load."),
        "bisect_seconds": (
            "Narrowing test length",
            "s",
            "When the hot test reports a failure under steady heat without naming a core, groups of cores are"
            " tested this long to find it.",
        ),
        "burst": (
            "Burst segment",
            "s",
            "Groups of cores switch between load and rest every few seconds, which swings the voltage hardest.",
        ),
        "warm": (
            "Warm segment",
            "s",
            f"Every core runs each test in turn while Tctl is held between {WARM_HOLD[1]:.0f} and"
            f" {WARM_HOLD[0]:.0f} {DEGREES}, or from {REST_MARGIN_C:.0f} {DEGREES} above the Tctl read before its"
            " load when that is warmer, over the same span and below the hot loads' hold.",
        ),
        "idle": (
            "Idle segment",
            "s",
            "A few cores wake briefly between long rests, where the clocks boost highest. Under two minutes they may"
            " wake too little to be judged.",
        ),
        "transient_window_s": (
            "Clean time needed, changing loads",
            "s",
            "Burst, warm and idle repeat until this much time passes without a failure. Tighten uses the same.",
        ),
        "endurance_window_s": (
            "Clean time needed, endurance",
            "s",
            "The endurance loads repeat until this much time passes without a failure.",
        ),
        "memory_seconds": ("Memory test length per core", "s", "How long stressapptest runs on each core."),
        "soak_seconds": ("Idle watch length", "s", "How long the machine sits without load at the end."),
    },
    "Temperature": {
        "cool_margin_c": (
            "Cool below the limit by",
            DEGREES,
            "After a heat stop, wait until the CPU is this far under the limit.",
        ),
        "cool_min_s": ("Shortest cool-down", "s", "Always rest at least this long after a heat stop."),
        "cool_cap_s": ("Longest cool-down", "s", "If the CPU is still too hot after this long, the session pauses."),
        "thermal_retries": (
            "Heat stops before pausing",
            "times",
            "Heat stops in a row on the same value before the session pauses.",
        ),
    },
    "When a test goes wrong": {
        "apparatus_retries": (
            "Retries for a test that cannot be judged",
            "times",
            "A test that stalls, does not start, or is killed by something else runs again this many times,"
            " then the session pauses.",
        ),
        "start_failure_threshold": (
            "Pause after first-value failures",
            "cores",
            "Pause when this many cores in a row fail the first value they try, a sign the setup is wrong."
            " 0 turns it off.",
        ),
        "stop_bound_s": (
            "Time allowed to stop a test",
            "s",
            "How long a test may take to end when asked before it is left behind as hung.",
        ),
    },
}
ORDER_LABELS = {
    Method.ALTERNATE: "Alternate across CCDs",
    Method.SEQUENTIAL: "One after another",
    Method.RANDOM: "Random",
}
THREADS = {"1t": "one thread", "2t": "two threads"}
BOTH = "Both mode"
BUTTON_TELLS = {
    "Start": "Start a new session with these settings",
    "Pause": "Pause: a one-core test finishes first, an all-core test stops",
    "Stop": "Stop now; the session stays paused",
    "Abort": "Put every owned core back to its baseline and end the session; Resume can take it up again",
    "Resume": "Go on with this session",
    "Validate": "Prove a completed session's values again",
    BOTH: "Prove a completed session's values together with the Curve Shaper table computed from them",
    "Continue": "After a setup change: carry the proven values into a new session",
    "Restart": "After a setup change: start over with the same settings",
}
SINGULAR = {"counts": "count", "passes": "pass", "times": "time", "cores": "core"}
SET_BY_THE_TAB = ("mode", "method", "selected", "stage_seconds", "starts")
STAGE_DEFAULT = next(f.default for f in fields(MachineConfig) if f.name == "stage_seconds")
STAGE_ORDER = tuple(load for load, _ in STAGE_DEFAULT)
CEILING = 1_000_000_000
DATABASE_FAILED = "database_failed: "
ASKED = " ask: "
BOX_WIDTH = 110
CORES_PER_ROW = 4  # equivalent-mutant: five boxes a row are no wider than the setting rows, six are
GRID_STATE = {
    Phase.NOT_STARTED: "pending",
    Phase.COARSE: "queued",
    Phase.FINE: "queued",
    Phase.PROVE: "queued",
    Phase.PROVEN: "passed",
}
SCHEDULING_SERVICES = ("ananicy-cpp", "scx_loader", "scx")
ENDED = frozenset({"completed", "aborted", "quarantined"})
TOOLS = ("y-cruncher", "stressapptest")


def _assert_every_knob_named() -> None:
    named = [name for knobs in KNOB_TEXT.values() for name in knobs]
    offered = [f.name for f in fields(MachineConfig) if f.name not in SET_BY_THE_TAB] + list(STAGE_ORDER)
    if sorted(named) != sorted(offered):
        raise AssertionError(f"KNOB_TEXT and the settings disagree: {sorted(set(named) ^ set(offered))}")


_assert_every_knob_named()


def settings_lines(cfg: MachineConfig) -> list[str]:
    stage_seconds = dict(cfg.stage_seconds)
    lines = [f"  Cores to tune: {', '.join(map(str, cfg.selected))}", f"  Core order: {ORDER_LABELS[cfg.method]}"]
    if cfg.starts:
        lines.append(f"  Starting values: {', '.join(f'core {core} at {value}' for core, value in cfg.starts)}")
    for knobs in KNOB_TEXT.values():
        for name, (label, unit, _) in knobs.items():
            value = stage_seconds[name] if name in STAGE_ORDER else getattr(cfg, name)
            if isinstance(value, bool):
                lines.append(f"  {label}: {'on' if value else 'off'}")
                continue
            said = spoken(value) if unit == "s" else ""
            shown = SINGULAR.get(unit, unit) if value == 1 else unit
            lines.append(f"  {label}: {value:g} {shown}".rstrip() + (f" ({said})" if said else ""))
    return lines


def scope_text(test: dict) -> str:
    cpus = json.loads(test["cpus_json"])
    vector = json.loads(test["vector_json"])
    load = f"cpus {cpu_ranges(cpus)}" if cpus else "no cpus loaded"
    values = ", ".join(f"{core} at {value}" for core, value in vector) if vector else "none recorded"
    return f"{load}, cores {values}"


def power_now() -> tuple[tuple[str, str], ...]:
    profile = power_profile()
    return ((("power profile", profile),) if profile is not None else ()) + read_power_state().named()


def stopped_services() -> list[str]:
    systemctl = tools.resolve("systemctl").path
    if systemctl is None:
        return []

    def answers(verb: str, unit: str) -> bool:
        command = [str(systemctl), verb, "--quiet", f"{unit}.service"]
        return subprocess.run(command, check=False, timeout=5).returncode == 0

    return [unit for unit in SCHEDULING_SERVICES if answers("is-enabled", unit) and not answers("is-active", unit)]


def labelled(text: str) -> str:
    for knobs in KNOB_TEXT.values():
        for name, (label, _, _) in knobs.items():
            text = re.sub(rf"\b{name}\b", f"'{label}'", text)
    return text


@dataclass(frozen=True, slots=True)
class SessionView:
    session_id: int
    status: str
    stored: Stored | None
    problem: str | None
    test: dict | None
    events: tuple[dict, ...]
    pause: dict | None
    endurance: tuple[int, int] | None = None

    def _paused_over(self, reason: PauseReason) -> bool:
        return self.pause is not None and self.pause["message"].startswith(f"{reason.value}:")

    def setup_changed(self) -> bool:
        return self._paused_over(PauseReason.SETUP_CHANGED)

    def written_by_another(self, boot: str) -> str | None:
        """The pause over another program's CO write in this boot, the only one a resume can take back."""
        theirs = self._paused_over(PauseReason.OUTSIDE_WRITE) and self.pause["boot_id"].replace("-", "") == boot
        return self.pause["message"] if theirs else None


def read_view(db: HistoryDB, boot: str) -> SessionView | None:
    stored = db.list_machine_sessions()
    if not stored:
        return None
    shown = next((each for each in stored if each.status in HELD_STATUSES), stored[0])
    session_id, status = shown.id, shown.status
    stored, problem = read_stored(db, session_id)
    test = db.open_tuner_test(session_id, boot)
    enduring = test is not None and test["stage"] == Stage.ENDURANCE
    return SessionView(
        session_id,
        status,
        stored,
        problem,
        test,
        tuple(db.get_tuner_events(session_id, limit=30)),
        db.last_tuner_event(session_id, "paused") if status == "paused" else None,
        db.endurance_tally(session_id) if enduring else None,
    )


NEXT_STEP = "next_step"
GOES_ON = ("Resume", "Start")


def facts_table(name: str, headers: list[str], rows: list[list[str]]) -> QTableWidget:
    table = data_table(name, headers)
    table.setRowCount(len(rows))
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
    table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    table.verticalHeader().hide()
    for row, cells in enumerate(rows):
        for column, cell in enumerate(cells):
            table.setItem(row, column, QTableWidgetItem(cell))
    table.setSizeAdjustPolicy(QTableWidget.SizeAdjustPolicy.AdjustToContents)
    return table


class SplitDialog(QDialog):
    """A completed session's split, the CO per core and the Curve Shaper table Both mode would write and prove."""

    def __init__(self, session_id: int, found: Split, parent: QWidget | None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"{BOTH}: session {session_id}")
        limits, bounds = dict(found.limits), dict(found.bounds)
        self.cores = facts_table(
            "CO per core",
            ["Core", "CO", "Single-core limit", "Failed at"],
            [
                [
                    str(core),
                    str(value),
                    f"{limits[core]}, CO past it" if core in found.past else str(limits[core]),
                    f"{bounds[core].value} in test {bounds[core].test} ({bounds[core].stage})"
                    if core in bounds
                    else "",
                ]
                for core, value in found.co
            ],
        )
        self.shaper = facts_table(
            "Curve Shaper", ["Band", *SHAPER_POINTS], [[band, *map(str, points)] for band, points in found.shaper]
        )
        left = "\n".join(f"{cells} left at 0: {reason}" for cells, reason in SPLIT_LEFT_AT_ZERO)
        self.shaper.setToolTip(left)
        self.shaper.setAccessibleDescription(left)
        binding = ", ".join(f"core {core}" for core in found.binding)
        self.start = QPushButton("Start")
        self.start.clicked.connect(self.accept)
        self.cancel = QPushButton("Cancel")
        self.cancel.clicked.connect(self.reject)
        self.cancel.setDefault(True)
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(self.start)
        buttons.addWidget(self.cancel)
        column = QVBoxLayout(self)
        column.addWidget(QLabel(f"CO per core, as session {session_id} holds it after its all-core stages"))
        column.addWidget(self.cores)
        column.addWidget(QLabel(f"Curve Shaper: Max at 50 C set by {binding}, {found.gap} between CO and limit"))
        column.addWidget(self.shaper)
        column.addWidget(QLabel("Start writes both and proves them in a new session."))
        column.addLayout(buttons)


class TunerTab(QWidget):
    tuner_running_changed = Signal(bool)
    tuner_core_testing = Signal(int, str)
    tuner_core_elapsed = Signal(int, float)
    tuner_core_info = Signal(int, int, str)
    tuner_core_gone = Signal(int)

    def __init__(
        self,
        db: HistoryDB | None,
        topology: CPUTopology | None,
        co_range: tuple[int, int] | None,
    ) -> None:
        super().__init__()
        self._db = db
        self._topology = topology
        self._co_range = co_range
        self._child: subprocess.Popen | None = None
        self._launched: list[str] = []  # equivalent-mutant: _reap reads it only after _launch set it
        self._running = False
        self._test_running = False
        self._view: SessionView | None = None
        self._shown: dict[int, tuple[str, int, str]] = {}
        self._tell_again = False
        self._newest_event: int | None = None
        self._knobs: dict[str, QWidget] = {}
        self._stage_spins: dict[str, QDoubleSpinBox] = {}
        self._core_boxes: dict[int, QCheckBox] = {}
        self._build()
        self.refresh()

    @property
    def is_running(self) -> bool:
        return running_driver() is not None

    def _build(self) -> None:
        layout = QHBoxLayout(self)
        layout.addWidget(self._build_settings(), 1)
        layout.addLayout(self._build_live(), 1)

    def _build_settings(self) -> QWidget:
        group = QGroupBox("Settings")
        self._settings = group
        column = QVBoxLayout(group)
        cores = QGridLayout()
        domain_of = {}
        for index, (core, info) in enumerate(sorted(self._topology.cores.items()) if self._topology else ()):
            box = QCheckBox(f"C{core}")
            box.setChecked(True)
            self._core_boxes[core] = box
            domain_of[core] = info.ccd
            cores.addWidget(box, index // CORES_PER_ROW, index % CORES_PER_ROW)
        column.addWidget(QLabel("Cores to tune"))
        column.addLayout(cores)
        column.addWidget(note("An unticked core keeps its value and is not tested."))
        shown = setting_grid()
        self._order = QComboBox()
        for method in Method:
            self._order.addItem(ORDER_LABELS[method], method.value)
            problem = order_problem(method, tuple(self._core_boxes), domain_of)
            if problem is not None:
                item = self._order.model().item(self._order.count() - 1)
                item.setEnabled(False)
                item.setToolTip(problem)
        self._order.setCurrentIndex(self._order.findData(default_method(tuple(self._core_boxes), domain_of).value))
        add_setting(
            shown,
            0,
            "Core order",
            self._order,
            "",
            "Which core is tested next. Alternating across CCDs lets one cool while the other works.",
        )
        defaults = {f.name: f.default for f in fields(MachineConfig) if f.name not in SET_BY_THE_TAB}
        defaults |= STAGE_DEFAULT
        for row, (name, (label, unit, about)) in enumerate(KNOB_TEXT[SHOWN].items(), start=1):
            add_setting(shown, row, label, self._knob(name, defaults[name]), unit, about)
        column.addLayout(shown)
        self._advanced_toggle = QToolButton()
        self._advanced_toggle.setText("Advanced settings")
        self._advanced_toggle.setCheckable(True)
        column.addWidget(self._advanced_toggle)
        self._advanced = QWidget()
        advanced = QVBoxLayout(self._advanced)
        advanced.setContentsMargins(0, 0, 0, 0)
        for title, knobs in KNOB_TEXT.items():
            if title == SHOWN:
                continue
            box = QGroupBox(title)
            rows = setting_grid()
            for row, (name, (label, unit, about)) in enumerate(knobs.items()):
                add_setting(rows, row, label, self._knob(name, defaults[name]), unit, about)
            box.setLayout(rows)
            advanced.addWidget(box)
        column.addWidget(self._advanced)
        column.addStretch(1)
        scroll = QScrollArea()
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setMinimumWidth(group.minimumSizeHint().width() + scroll.verticalScrollBar().sizeHint().width())
        scroll.setWidget(group)
        self._advanced.setVisible(False)
        self._advanced_toggle.toggled.connect(self._advanced.setVisible)
        return scroll

    def _knob(self, name: str, default) -> QWidget:
        if isinstance(default, bool):
            widget = QCheckBox()
            widget.setChecked(default)
        elif isinstance(default, int):
            widget = QSpinBox()
            if name == "max_offset":
                low = self._co_range[0] if self._co_range is not None else default
                widget.setRange(low, -1)
                widget.setValue(max(default, low))
            else:
                widget.setRange(int(KNOB_FLOOR[name]), CEILING)
                widget.setValue(default)
        else:
            widget = QDoubleSpinBox()
            widget.setDecimals(0)
            widget.setRange(1.0 if name in STAGE_ORDER else KNOB_FLOOR[name], CEILING)
            widget.setValue(default)
        if not isinstance(widget, QCheckBox):
            widget.setFixedWidth(BOX_WIDTH)
        if name in STAGE_ORDER:
            self._stage_spins[name] = widget
        else:
            self._knobs[name] = widget
        return widget

    def _build_live(self) -> QVBoxLayout:
        column = QVBoxLayout()
        self._status = copyable("No tuning session")
        self._status.setWordWrap(True)
        self._range = QLabel("")
        self._range.setWordWrap(True)
        self._driver = copyable("")
        self._driver.setWordWrap(True)
        wear(self._driver, "color: $COLOR_TEXT_DIM;")
        self._test = QLabel("")
        self._test.setWordWrap(True)
        self._reminder = copyable("")
        self._reminder.setWordWrap(True)
        column.addWidget(self._status)
        column.addWidget(self._range)
        column.addWidget(self._driver)
        column.addWidget(self._test)
        column.addWidget(self._reminder)
        buttons = QGridLayout()
        self._buttons: dict[str, QPushButton] = {}
        for name, action in (
            ("Start", self._on_start),
            ("Pause", lambda: self._signal(signal.SIGUSR1, "pause: a one-core test finishes, an all-core test stops")),
            ("Stop", lambda: self._signal(signal.SIGTERM, "stop now; the session stays paused")),
            ("Abort", self._on_abort),
            ("Resume", lambda: self._on_session("resume")),
            ("Validate", lambda: self._on_session("validate")),
            ("Continue", lambda: self._on_session("continue")),
            ("Restart", lambda: self._on_session("restart")),
            (BOTH, self._on_both),
        ):
            button = QPushButton(name)
            button.setToolTip(BUTTON_TELLS[name])
            button.setAccessibleDescription(BUTTON_TELLS[name])
            button.clicked.connect(action)
            buttons.addWidget(button, *divmod(len(self._buttons), 4))
            self._buttons[name] = button
        for name in GOES_ON:
            wear(self._buttons[name], button_qss("BTN_GREEN", f'[{NEXT_STEP}="true"]'))
        wear(self._buttons["Abort"], button_qss("BTN_RED"))
        column.addLayout(buttons)
        self._cores = data_table("Tuned cores", ["Core", "Tuner value", "Phase", "Failed at", "Final value"])
        self._cores.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._cores.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._cores.verticalHeader().hide()
        column.addWidget(self._cores, 1)
        self._events = QPlainTextEdit()
        self._events.setAccessibleName("Session log")
        self._events.setReadOnly(True)
        column.addWidget(self._events, 1)
        return column

    def config(self) -> MachineConfig:
        values = {
            name: widget.isChecked() if isinstance(widget, QCheckBox) else widget.value()
            for name, widget in self._knobs.items()
        }
        return MachineConfig(
            Mode.CO,
            Method(self._order.currentData()),
            tuple(core for core, box in self._core_boxes.items() if box.isChecked()),
            stage_seconds=tuple((load, self._stage_spins[load].value()) for load in STAGE_ORDER),
            **values,
        )

    def _show_settings(self, view: SessionView | None) -> None:
        held = view.stored if view is not None and view.status in HELD_STATUSES else None
        if held is not None:
            cfg = held.config
            for name, widget in self._knobs.items():
                if isinstance(widget, QCheckBox):
                    widget.setChecked(getattr(cfg, name))
                else:
                    widget.setValue(getattr(cfg, name))
            for load, seconds in cfg.stage_seconds:
                self._stage_spins[load].setValue(seconds)
            self._order.setCurrentIndex(self._order.findData(cfg.method.value))
            for core, box in self._core_boxes.items():
                box.setChecked(core in cfg.selected)
        self._settings.setTitle("Settings" if held is None else f"Session {held.session_id} settings")
        for widget in (*self._knobs.values(), *self._stage_spins.values(), self._order, *self._core_boxes.values()):
            widget.setEnabled(held is None)

    def set_test_running(self, running: bool) -> None:
        self._test_running = running
        self._enable_controls()

    def tell_cores_again(self) -> None:
        self._tell_again = True
        self.refresh()

    def refresh(self) -> None:
        self._reap()
        running = self.is_running
        if running != self._running:
            self._running = running
            self._tell_again = True
            self.tuner_running_changed.emit(running)
        seen = self._view
        self._view = read_view(self._db, kernel.read_boot_id()) if self._db is not None else None
        self._show_settings(self._view)
        if seen is not None and self._view is not None and seen.status not in ENDED and self._view.status in ENDED:
            self._remind()
        self._range.setText("Power now: " + (power_text(power_now()) or "unreadable"))
        self._show()
        self._enable_controls()

    def _remind(self) -> None:
        try:
            stopped = stopped_services()
        except (OSError, subprocess.SubprocessError) as e:
            self._reminder.setText(f"The scheduling services could not be checked: {e}")
            return
        commands = " && ".join(f"sudo systemctl start {unit}.service" for unit in stopped)
        self._reminder.setText(
            f"The session has ended and {' and '.join(stopped)} {'is' if len(stopped) == 1 else 'are'} enabled"
            f" but stopped. Start {'it' if len(stopped) == 1 else 'them'} again with: {commands}"
            if stopped
            else ""
        )

    def waiting_session(self) -> SessionView | None:
        view = self._view
        return view if view is not None and view.status in HELD_STATUSES else None

    def _tell(self, status: str) -> None:
        self._status.setText(status)
        self._status.setToolTip(status)

    def _show(self) -> None:
        view = self._view
        self._show_test(view)
        self._show_cores(view)
        self._show_events(view)
        if view is None:
            off = "History is off: no history database is open, so no session is shown"
            self._tell("No tuning session" if self._db else off)
            return
        reason = "" if view.pause is None else f". {pause_text(view.pause['message'])}"
        shown = shown_status(view.status, self._running)
        status = SESSION_STATUS_LABELS.get(shown, shown)
        unread = "" if view.problem is None else f"; {view.problem}"
        self._tell(f"Session {view.session_id}: {status}{reason}{unread}")

    def _show_test(self, view: SessionView | None) -> None:
        test = view.test if view is not None and self._running else None
        if test is None:
            self._test.setText("")
            return
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(test["started_at"])).total_seconds()
        if test["stage"] in ONE_CORE_STAGES:
            what = f"core {test['core']} at {test['value']}, {THREADS.get(test['klass'], test['klass'])}"
        else:
            what = scope_text(test)
        tally = "" if view.endurance is None else "; {} endurance tests ended, {} failed".format(*view.endurance)
        self._test.setText(
            f"Testing {what}: {stage_label(test['stage'])}, {elapsed:.0f} of {test['seconds_asked']:.0f} s{tally}"
        )
        for core in self._loaded_cores(test):
            self.tuner_core_elapsed.emit(core, elapsed)

    def _loaded_cores(self, test: dict) -> tuple[int, ...]:
        if test["stage"] in ONE_CORE_STAGES:
            return (test["core"],)
        cpus = set(json.loads(test["cpus_json"]))
        cores = sorted(self._topology.cores.items()) if self._topology is not None else ()
        return tuple(core for core, info in cores if cpus.intersection(info.logical_cpus))

    def _show_cores(self, view: SessionView | None) -> None:
        records = view.stored.cores if view is not None and view.stored is not None else ()
        self._cores.setRowCount(len(records))
        for core in self._shown.keys() - {record.core for record in records}:
            del self._shown[core]
            self.tuner_core_gone.emit(core)
        testing = self._loaded_cores(view.test) if records and view.test is not None and self._running else ()
        completed = view is not None and view.status == "completed"
        again, self._tell_again = self._tell_again, False
        for row, record in enumerate(records):
            fail = "" if record.fb is None else str(record.fb)
            stands = view.stored.config.kept(record.value) if completed else record.value
            final = str(stands) if completed else ""
            texts = (str(record.core), str(record.value), tuner_phase_label(record.phase), fail, final)
            for column, text in enumerate(texts):
                self._cores.setItem(row, column, QTableWidgetItem(text))
            state = "testing" if record.core in testing else GRID_STATE[record.phase]
            shown = (state, stands, record.phase.value)
            if again or self._shown.get(record.core) != shown:
                self._shown[record.core] = shown
                self.tuner_core_info.emit(record.core, stands, record.phase.value)
                self.tuner_core_testing.emit(record.core, state)

    def _show_events(self, view: SessionView | None) -> None:
        events = view.events if view is not None else ()
        newest = events[-1]["id"] if events else None
        if newest == self._newest_event:
            return
        self._newest_event = newest
        self._events.setPlainText(
            "\n".join(
                f"{format_local(event['timestamp'])}  {event_text(event['severity'], event['message'])}"
                for event in events
            )
        )
        self._events.verticalScrollBar().setValue(self._events.verticalScrollBar().maximum())

    def _enable_controls(self) -> None:
        view = self._view
        idle = not self._running and not self._test_running and self._child is None
        status = view.status if view is not None else None
        readable = view is not None and view.stored is not None
        self._buttons["Start"].setEnabled(idle and self._co_range is not None and bool(self._core_boxes))
        for name in ("Pause", "Stop"):
            self._buttons[name].setEnabled(self._running)
        self._buttons["Abort"].setEnabled(self._running or (idle and status in ("running", "paused")))
        self._buttons["Resume"].setEnabled(
            idle and readable and status in ("running", "paused", "aborted", "quarantined")
        )
        self._buttons["Validate"].setEnabled(idle and readable and status == "completed")
        self._buttons[BOTH].setEnabled(
            idle and readable and status == "completed" and view.stored.config.mode is Mode.CO
        )
        for name in ("Continue", "Restart"):
            self._buttons[name].setEnabled(idle and readable and view.setup_changed())
        self._mark_the_next_step()

    def _mark_the_next_step(self) -> None:
        next_step = next((name for name in GOES_ON if self._buttons[name].isEnabled()), GOES_ON[-1])
        for name in GOES_ON:
            button = self._buttons[name]
            button.setProperty(NEXT_STEP, name == next_step)
            button.style().unpolish(button)  # equivalent-mutant: polish alone re-reads the sheet too; Qt names both
            button.style().polish(button)  # equivalent-mutant: unpolish alone re-reads the sheet too; Qt names both

    def _note(self, text: str, logged: str = "") -> None:
        log.info("tuner tab: %s %s", text, logged)
        self._driver.setText(text)

    def _tools_ready(self) -> bool:
        return all(ensure_tool(self, key) for key in TOOLS)

    def _scheduler_allows(self) -> bool:
        problem = sched_ext_note()
        if problem is None:
            return True
        answer = QMessageBox.question(
            self,
            "Another scheduler is running",
            f"{problem}\n\nFor clean results stop it first: scxctl stop, or systemctl stop scx_loader."
            "\n\nStart anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _on_start(self) -> None:
        if not self._tools_ready() or not self._scheduler_allows():
            return
        state = data_dir() / "tuner"
        state.mkdir(parents=True, exist_ok=True)
        path = state / "start-config.json"
        atomic_write(path, json.dumps(config_to_json(self.config())))
        self._launch(["--start", "--config", str(path)])

    def _ask(self, lines: list[str], args: list[str]) -> None:
        named = next((name for name in ("Continue", "Validate") if f"--{name.lower()}" in args), "Start")
        box = QMessageBox(QMessageBox.Icon.Question, f"{named} tuning?", "\n".join(lines), parent=self)
        start = box.addButton(named, QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if box.clickedButton() is start:
            self._launch([*args, "--acknowledge"])

    def _on_session(self, action: str) -> None:
        view = self._view
        if view is None or not self._tools_ready() or not self._scheduler_allows():
            return
        extra: list[str] | None = []
        if action == "resume" and view.status == "quarantined":
            extra = self._reengage(view.session_id)
        elif action == "resume":
            written = view.written_by_another(kernel.read_boot_id())
            extra = [] if written is None else self._take_back(view.session_id, written)
        if extra is None:
            return
        self._launch([f"--{action}", "--session", str(view.session_id), *extra])

    def _on_both(self) -> None:
        view = self._view
        if view is None or view.stored is None or not self._tools_ready() or not self._scheduler_allows():
            return
        found = split_of(self._db, view.stored)
        if isinstance(found, str):
            self._note(f"{BOTH}: {found}")
            return
        dialog = SplitDialog(view.session_id, found, self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        if accepted:
            self._launch(["--start", "--both", str(view.session_id)])

    def _reengage(self, session_id: int) -> list[str] | None:
        answer = QMessageBox.question(
            self,
            "Re-engage Tuning",
            f"Session {session_id} is quarantined: it crashed three times in a row with no test surviving."
            " Re-engage it on proven ground? A core proven at a value that survived keeps it; every other core"
            " proves again three steps behind its last survived value, or from stock where none survived.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ["--reengage"] if answer == QMessageBox.StandardButton.Yes else None

    def _take_back(self, session_id: int, pause: str) -> list[str] | None:
        answer = QMessageBox.question(
            self,
            "Take the cores back",
            f"Session {session_id} is paused. {pause_text(pause)}.\n"
            "Each core is named with the tuner's value, then the value it holds now.\n"
            "Write the tuner's values again and go on?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ["--take-back"] if answer == QMessageBox.StandardButton.Yes else None

    def _on_abort(self) -> None:
        view = self._view
        said = (
            "Abort the session? Every owned core goes back to its baseline and the session stops as aborted;"
            " Resume can take it up again."
        )
        if view is not None and view.stored is None:
            said = (
                f"Abort the session? It stops as aborted unread, as {view.problem}, and stays in History as stored."
                " Every core its CO journal shows it wrote in this boot goes back to stock; when the journal cannot"
                " be read or another session wrote after it, no CO is written: reboot or check the CO before tuning"
                " again."
            )
        answer = QMessageBox.question(
            self,
            "Abort Tuning",
            said,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if running_driver() is None and self._view is not None:
            self._launch(["--abort", "--session", str(self._view.session_id)])
        else:
            self._signal(signal.SIGUSR2, "abort")

    def _signal(self, number: signal.Signals, meaning: str) -> None:
        pid = running_driver()
        if pid is None:
            self._note("No tuner is running")
            return
        try:
            os.kill(pid, number)
        except OSError as e:
            self._note(f"Could not ask the tuner to {meaning}: {e}", f"driver {pid}")
            return
        self._note(f"Asked the tuner to {meaning}", f"driver {pid}")

    def _launch(self, args: list[str]) -> None:
        state = data_dir() / "tuner"
        state.mkdir(parents=True, exist_ok=True)
        output = state / "driver.log"
        command = [sys.executable, "-m", "corecycler.tuner.live_hw", "--write", *args]
        if self._db is not None:
            command += ["--db", str(self._db.path)]
        environment = {**child_environment(), **tools.configured_environment()}
        with output.open("w") as out:
            self._child = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=environment,
                start_new_session=True,
            )
        self._launched = args
        hand_back(output)
        self._note("Tuner started", " ".join(args))
        self._enable_controls()

    def _reap(self) -> None:
        if self._child is None:
            return
        code = self._child.poll()
        if code is None:
            return
        self._child = None
        meaning = EXIT_MEANINGS.get(code, f"exit {code}")
        lines = self._driver_output()
        last = (
            next((line for line in reversed(lines) if line.strip()), "") if code in (EXIT_REFUSED, EXIT_LOCKED) else ""
        )
        reason = labelled(last.removeprefix(f"{MODULE_COMMAND}: "))
        self._note(f"Tuner ended: {meaning}" + (f": {reason}" if reason else ""))
        failure = next((line.partition(DATABASE_FAILED)[2] for line in reversed(lines) if DATABASE_FAILED in line), "")
        if failure:
            QMessageBox.critical(self, "The history database failed", failure)
        if code == EXIT_ASKS:
            self._ask([line.partition(ASKED)[2] for line in lines if ASKED in line], self._launched)

    def _driver_output(self) -> list[str]:
        try:
            return (data_dir() / "tuner" / "driver.log").read_text().splitlines()
        except OSError as e:
            return [f"its output cannot be read: {e}"]

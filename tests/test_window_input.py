"""What the Tab key, a screen reader and the mouse meet in the whole window."""

from __future__ import annotations

import sys as _sys
from collections import Counter

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QAccessible, QGuiApplication, QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QComboBox, QScrollArea, QTableWidget

from corecycler.engine.scheduler import CoreTestStatus
from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.gui import memory_tab, smu_tab
from corecycler.history.db import CoreResultRecord, RunRecord
from corecycler.monitor.memory import DIMMInfo
from corecycler.smu.driver import RyzenSMU
from tests._tuner_world import save_machine_session
from tests.test_main_window_wiring import _build, db, no_modal  # noqa: F401
from tests.test_smu_tab_profile import a_mailbox_that_answers

TABS = ("Configuration", "Results", "Monitor", "Curve-Tuner", "Auto-Tuner", "History", "Memory")
CORES = 16
BANDS = ("Min", "Low", "Medium", "High", "Max")
MOST_STOPS = 200


def filled(monkeypatch, tmp_path, db, held="paused"):  # noqa: F811
    """The records behind full tables, on a CPU whose Curve Optimizer and Curve Shaper can both be written. A paused
    tuning session locks the Auto-Tuner's settings; without one they can be changed. Returns what opens a window."""
    monkeypatch.setattr(RyzenSMU, "is_available", staticmethod(lambda *a, **k: True))
    monkeypatch.setattr(smu_tab, "core_map_blocked", lambda smu: None)
    a_mailbox_that_answers(monkeypatch, RyzenSMU)
    monkeypatch.setattr(memory_tab, "read_dimm_info", lambda: ([DIMMInfo(locator="A1"), DIMMInfo(locator="B1")], None))
    run = db.create_run(RunRecord(status="completed", backend="mprime", stress_mode="SSE", total_cores=1))
    db.insert_core_result(CoreResultRecord(run_id=run, core_id=0, passed=True))
    if held is not None:
        save_machine_session(db, tmp_path, held)
    cpu = CPUTopology(model_name="AMD Ryzen 9 9950X3D 16-Core Processor", family=26, model=0x44, physical_cores=CORES)
    for core in range(CORES):
        cpu.cores[core] = PhysicalCore(core_id=core, ccd=core // 8, ccx=None, logical_cpus=(core, core + CORES))

    def opened():
        shown = _build(monkeypatch, tmp_path, db=db, topology=cpu)
        shown._results_tab.init_cores({core: CoreTestStatus(core_id=core, state="pending") for core in range(CORES)})
        shown._monitor_tab._toggle_btn.setChecked(True)
        shown._history_tab._context_table.selectRow(0)
        shown._history_tab._runs_table.selectRow(0)
        shown.resize(1024, 640)
        shown.show()
        shown.activateWindow()
        QApplication.processEvents()
        return shown

    return opened


@pytest.fixture(params=["paused"])
def window(monkeypatch, tmp_path, db, request):  # noqa: F811
    shown = filled(monkeypatch, tmp_path, db, request.param)()
    yield shown
    shown._history_db = None


def spoken_name(control) -> str:
    """What a screen reader says a control is. Qt on Linux names a drop-down by its choice, so its label counts."""
    said = QAccessible.queryAccessibleInterface(control)
    if isinstance(control, QComboBox):
        return " ".join(label.text(QAccessible.Text.Name) for label, _ in said.relations())
    return said.text(QAccessible.Text.Name)


def turned_to(window, tab: str):
    pages = window._tabs
    pages.setCurrentIndex([pages.tabText(index) for index in range(pages.count())].index(tab))
    QApplication.processEvents()
    pages.tabBar().setFocus()
    return pages


def tab_stops(window, tab: str) -> list:
    """The controls the Tab key stops at, in order, from the tab bar until it is back there."""
    pages = turned_to(window, tab)
    stops = []
    while len(stops) < MOST_STOPS:
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
        if QApplication.focusWidget() is pages.tabBar():
            return stops
        stops.append(QApplication.focusWidget())
    pytest.fail(f"the Tab key never comes back, it goes round in {[spoken_name(stop) for stop in stops[-CORES:]]}")


CORE_BOXES = [f"C{core}" for core in range(CORES)]
LOG = ["Tuned cores", "Session log"]
STOPS = {
    "Configuration": [
        *("Preset", "Program Test program", "Instruction set", "Threads per core", "FFT size", "Time per core"),
        *("Rounds", "Pause between cores", "Idle watch after each core", "Temperature limit", "Changing load"),
        *("Stop at the first error", *CORE_BOXES),
    ],
    "Results": ["Results per core", "Test Log"],
    "Monitor": ["Package View", "Frequency per core"],
    "Curve-Tuner": [
        *("Curve Optimizer per core", *(f"Core {core} value to set" for core in range(CORES))),
        *("Fill from CPU", "Set changed", "Set all to 0", "Remember current values", "Save values to file"),
        *("Load values from file", *(f"Curve Shaper {band} at {at} C" for band in BANDS for at in (-5, 50, 90))),
        *("Write Shaper", "Shaper to 0"),
    ],
    "Auto-Tuner": {
        "paused": ["Advanced settings", "Start", "Abort", "Resume", *LOG],
        None: [
            *(*CORE_BOXES, "Core order Settings", "Deepest offset to try", "Safety margin", "Temperature limit"),
            *("Memory test", "Idle watch", "Endurance", "Advanced settings", "Start", *LOG),
        ],
    },
    "History": {
        "paused": ["Show", "Delete Selected", "Tuning sessions", "Results per core", "Events"],
        None: ["Show", "Delete Selected", "Setups", "Stress tests", "Results per core", "Events"],
    },
    "Memory": ["Memory modules", "Refresh", "Duration:", "Tool: Memory stress test", "Run"],
}


@pytest.mark.req("UI5.keyboard")
@pytest.mark.parametrize("tab", TABS)
@pytest.mark.parametrize("window", ["paused", None], indirect=True, ids=["a paused session", "no session"])
def test_the_tab_key_goes_through_the_controls_of_a_tab_in_the_order_they_are_read(window, tab, request):
    told = STOPS[tab]
    if isinstance(told, dict):
        told = told[request.node.callspec.params["window"]]
    assert [spoken_name(stop) for stop in tab_stops(window, tab)] == [*told, "Start test"]


@pytest.mark.req("UI5.keyboard")
@pytest.mark.parametrize("tab", TABS)
def test_the_tab_key_leaves_every_table_and_each_control_it_stops_at_has_a_name_of_its_own(window, tab):
    stops = tab_stops(window, tab)
    tables = [table for table in window._tabs.currentWidget().findChildren(QTableWidget) if table.isVisible()]
    assert all(table.rowCount() for table in tables)
    assert {table for table in tables if table.focusPolicy() != Qt.FocusPolicy.NoFocus} <= set(stops)
    names = Counter(spoken_name(stop) for stop in stops)
    assert [(type(stop).__name__, name) for stop in stops if not (name := spoken_name(stop)) or names[name] > 1] == []


@pytest.mark.req("UI5.keyboard")
def test_the_tab_key_goes_from_core_to_core_in_view_and_on_to_the_buttons_that_write_them(window):
    stops = tab_stops(window, "Curve-Tuner")
    fields = list(window._smu_tab._spinboxes.values())
    first = stops.index(fields[0])
    assert stops[first : first + CORES] == fields
    assert [spoken_name(stop) for stop in stops[first - 1 : first + CORES + 2]] == [
        "Curve Optimizer per core",
        *(f"Core {core} value to set" for core in range(CORES)),
        "Fill from CPU",
        "Set changed",
    ]
    for field in (fields[-1], fields[0]):
        field.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        assert field.parentWidget().rect().contains(field.geometry())
    shaper = [spoken_name(stop) for stop in stops if stop in window._smu_tab._shaper_spins[1]]
    assert shaper == ["Curve Shaper Low at -5 C", "Curve Shaper Low at 50 C", "Curve Shaper Low at 90 C"]


@pytest.mark.req("UI5.keyboard")
def test_the_history_table_says_whether_it_lists_stress_tests_or_tuning_sessions(window):
    history = window._history_tab
    said = {}
    for index in range(history._view_select.count()):
        history._view_select.setCurrentIndex(index)
        said[history._view_select.itemData(index)] = history._runs_table.accessibleName()
    assert said == {"grouped": "Stress tests", "all": "Stress tests", "tuner": "Tuning sessions"}


@pytest.mark.req("UI5.copy")
@pytest.mark.parametrize(
    ("tab", "page", "line"),
    [
        ("Auto-Tuner", "_tuner_tab", "_status"),
        ("Auto-Tuner", "_tuner_tab", "_driver"),
        ("Auto-Tuner", "_tuner_tab", "_reminder"),
        ("Curve-Tuner", "_smu_tab", "_status_label"),
        ("History", "_history_tab", "_detail_info"),
        ("Memory", "_memory_tab", "_summary_label"),
        ("Memory", "_memory_tab", "_deps_label"),
        ("Memory", "_memory_tab", "_stress_status"),
        ("Memory", None, "_status_msg"),
    ],
)
def test_a_line_that_gives_a_reason_a_result_or_a_command_can_be_selected_and_copied(window, tab, page, line):
    turned_to(window, tab)
    shown = getattr(window if page is None else getattr(window, page), line)
    shown.setText("sudo systemctl start x")
    QApplication.processEvents()
    QGuiApplication.clipboard().clear()
    ends = QPoint(1, shown.height() // 2), QPoint(shown.width() - 2, shown.height() - 2)
    QTest.mousePress(shown, Qt.MouseButton.LeftButton, pos=ends[0])
    QTest.mouseMove(shown, ends[1])
    QTest.mouseRelease(shown, Qt.MouseButton.LeftButton, pos=ends[1])
    QTest.keySequence(QApplication.focusWidget(), QKeySequence.StandardKey.Copy)
    QTest.keyRelease(QApplication.focusWidget(), Qt.Key.Key_Control)
    assert QGuiApplication.clipboard().text() == "sudo systemctl start x"


def turn_the_wheel(window, field, notches: int) -> None:
    at = QPointF(field.mapTo(window, field.rect().center()))
    QTest.wheelEvent(window.windowHandle(), at, QPoint(0, 120 * notches))
    QApplication.processEvents()


def held(field) -> float:
    return field.currentIndex() if isinstance(field, QComboBox) else field.value()


@pytest.mark.req("UI5.wheel")
@pytest.mark.parametrize("window", [None], indirect=True, ids=["no session"])
@pytest.mark.parametrize("tab", ["Configuration", "Curve-Tuner", "Auto-Tuner", "History", "Memory"])
def test_the_wheel_changes_no_field_that_is_not_in_use(window, tab):
    window.resize(1600, 4000)
    window._tuner_tab._advanced_toggle.setChecked(True)
    page = turned_to(window, tab).currentWidget()
    fields = [
        field
        for kind in (QAbstractSpinBox, QComboBox)
        for field in page.findChildren(kind)
        if field.isEnabled() and field.isVisible()
    ]
    assert fields
    for field in fields:
        at_rest = held(field)
        for notches in (-1, 1):
            turn_the_wheel(window, field, notches)
            assert (spoken_name(field), held(field)) == (spoken_name(field), at_rest)
    assert QApplication.focusWidget() is window._tabs.tabBar()


@pytest.mark.req("UI5.wheel")
def test_the_wheel_over_a_field_scrolls_its_page_and_changes_the_field_once_it_is_in_use(window):
    config = turned_to(window, "Configuration").currentWidget()
    page, field = config.findChild(QScrollArea).verticalScrollBar(), config._time_spin
    at_rest = field.value()
    turn_the_wheel(window, field, -1)
    assert (page.value() > 0, field.value()) == (True, at_rest)
    field.setFocus()
    scrolled = page.value()
    turn_the_wheel(window, field, 1)
    assert (page.value(), field.value()) == (scrolled, at_rest + field.singleStep())

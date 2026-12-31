"""A window that is open while the desktop changes between light and dark."""

from __future__ import annotations

import re
import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from corecycler.engine.scheduler import CoreTestStatus
from corecycler.gui import style
from corecycler.gui.widgets import note
from corecycler.gui.widgets.core_grid import CoreCell
from corecycler.history.db import CoreResultRecord, RunRecord
from tests.test_main_window_wiring import db, no_modal  # noqa: F401
from tests.test_theme import BREEZE_DARK, BREEZE_LIGHT
from tests.test_window_input import TABS, filled, turned_to

LIGHT, DARK = Qt.ColorScheme.Light, Qt.ColorScheme.Dark
PALETTES = {LIGHT: BREEZE_LIGHT, DARK: BREEZE_DARK}
STATES = ("pending", "queued", "testing", "passed", "failed", "skipped", "unjudged", "backoff", "mem_stress")


@pytest.fixture
def desktop():
    """Changes the desktop's scheme in the order Qt does: it announces the scheme and sets the palette after that."""
    app = QApplication.instance() or QApplication([])
    original = QPalette(app.palette())
    style.follow(app)

    def change(scheme: Qt.ColorScheme) -> None:
        app.styleHints().colorSchemeChanged.emit(scheme)
        app.setPalette(PALETTES[scheme])
        QApplication.processEvents()

    yield change
    app.styleHints().colorSchemeChanged.disconnect()
    app.setPalette(original)
    style.use_scheme(style.LIGHT, QPalette())


def with_every_state(window):
    """Every colour a state has is on the screen: each core state, a failure, a changed value and a stale reading.
    The window takes no reading of its own any more, which would change the picture on a slow machine."""
    window._tick_timer.stop()
    statuses = {core: CoreTestStatus(core_id=core, state=state, errors=core % 2) for core, state in enumerate(STATES)}
    window._results_tab.init_cores(statuses)
    for core, state in enumerate(STATES):
        window._core_grid.update_core_status(core, CoreTestStatus(core_id=core, state=state))
    window._smu_tab._spinboxes[1].setValue(-7)
    monitor = window._monitor_tab
    monitor._show_read(monitor._tctl_label, "Tctl: 70.0 C")
    monitor._show_read(monitor._tctl_label, None)
    return window


DIM, QUIET = "color: $COLOR_TEXT_DIM;", "color: $COLOR_MUTED; font: 9px monospace;"
READING = "font: bold 11px monospace; padding: 2px;"
FILLED = "$COLOR_MUTED_DARKER $COLOR_MUTED"
WORN = {
    "window: AMD Ryzen 9 9950X3D 16-Core Processor": "padding: 4px 6px;",
    "window: 16C/0T": f"{DIM} padding: 0 6px;",
    **{f"{place}: CCD {ccd}": f"{DIM} padding: 1px 4px;" for place in ("window", "Monitor") for ccd in (0, 1)},
    "window._start_btn": "$BTN_GREEN $COLOR_PASS_DARK $BORDER_DIM $COLOR_MUTED",
    "window._stop_btn": "$BTN_RED $COLOR_FAIL_DARK $BORDER_DIM $COLOR_MUTED",
    "window:   At start: MSR and ryzen_smu driver could not be opened": "color: $COLOR_WARN_SOFT;",
    "Configuration._preset_about": DIM,
    "Configuration._runs_note": DIM,
    "Results._passed_label": "color: $COLOR_PASS; font-weight: bold;",
    "Results._failed_label": "color: $COLOR_FAIL; font-weight: bold;",
    "Results._unjudged_label": "color: $COLOR_WARN; font-weight: bold;",
    **{f"Monitor._{read}_label": READING for read in ("tctl", "vcore", "power", "max_freq", "ppt", "tdc", "edc")},
    "Monitor._toggle_btn": "$BG_SELECTED $COLOR_ON_SELECTED $COLOR_ACTIVE",
    "Monitor._per_core_scroll": "QScrollArea { border: none; }",
    "Curve-Tuner._profile_banner": "$BG_SELECTED $COLOR_ON_SELECTED",
    "Curve-Tuner._status_label": "color: $COLOR_PASS;",
    "Curve-Tuner: Values set here last until the next reboot; the BIOS keeps its own.": (
        "color: $COLOR_ORANGE; padding: 8px;"
    ),
    "Auto-Tuner._driver": DIM,
    "Auto-Tuner: Start": f"$BTN_GREEN {FILLED}",
    "Auto-Tuner: Abort": f"$BTN_RED {FILLED}",
    "Auto-Tuner: Resume": f"$BTN_GREEN {FILLED}",
    "History._bios_label": "color: $COLOR_WARN; font-weight: bold;",
    "History._counts_label": "font-weight: bold;",
    "History._detail_info": f"{DIM} padding: 2px;",
    "Memory._cal_label": QUIET,
    "Memory._deps_label": QUIET,
    "Memory._mc_missing_label": "color: $COLOR_MUTED; font: 10px monospace; padding: 8px;",
    "Memory._spd_unavailable_label": "color: $COLOR_MUTED; font: 10px monospace; padding: 4px;",
    "Memory._stop_btn": f"$BTN_RED {FILLED}",
}


def worn(window) -> dict[str, str]:
    """What each widget wears, by its page and the name the page gives it, else its text: its style sheet, or the
    colors in it when it has rules for more than one state. The explanation under a field, which has no name, is left
    out."""
    pages = {**{tab: window._tabs.widget(index) for index, tab in enumerate(TABS)}, "window": window}
    held = [(f"{where}.{name}", value) for where, page in pages.items() for name, value in vars(page).items()]
    named = {id(value): name for name, value in held if isinstance(value, QWidget)}
    looks = {}
    for widget in window.findChildren(QWidget):
        sheet = widget.property(style.SHEET)
        if not sheet or isinstance(widget, CoreCell) or sheet == DIM and id(widget) not in named:
            continue
        colors = re.findall(r"\$\w+", sheet)
        where = next(where for where, page in pages.items() if page.isAncestorOf(widget))
        name = named.get(id(widget)) or f"{where}: {widget.text()}"
        looks[name] = " ".join(colors) if len(colors) > 1 else sheet
    return looks


@pytest.mark.req("UI5.scheme")
def test_what_stands_out_in_the_window_and_what_stays_quiet(monkeypatch, tmp_path, db):  # noqa: F811
    window = filled(monkeypatch, tmp_path, db)()
    shown = worn(window)
    window._history_db = None
    assert shown == WORN
    assert note("What a field does.").property(style.SHEET) == DIM


def pictures(window) -> dict:
    shots = {}
    for tab in TABS:
        turned_to(window, tab)
        QApplication.processEvents()
        shots[tab] = window.grab().toImage()
    return shots


@pytest.mark.req("UI5.scheme")
@pytest.mark.parametrize(("first", "then"), [(LIGHT, DARK), (DARK, LIGHT)], ids=["to dark", "to light"])
def test_a_window_open_while_the_desktop_changes_its_scheme_looks_like_one_opened_after_it(
    desktop,
    monkeypatch,
    tmp_path,
    db,  # noqa: F811
    first,
    then,
):
    for run, status in enumerate(("completed", "crashed", "stopped", "completed")):
        failed = run % 2
        made = db.create_run(RunRecord(status=status, backend="mprime", stress_mode="SSE", cores_failed=failed))
        db.insert_core_result(CoreResultRecord(run_id=made, core_id=0, passed=not failed))
    opened = filled(monkeypatch, tmp_path, db)
    desktop(first)
    window = with_every_state(opened())
    assert [label.text() for label in window.findChildren(QLabel) if "$" in label.text()] == []
    before = pictures(window)
    turned_to(window, "History")
    desktop(then)
    left_open = window.grab().toImage()
    after = pictures(window)
    fresh = with_every_state(opened())
    expected = pictures(fresh)
    for shown in (window, fresh):
        shown._history_db = None
    assert [tab for tab in TABS if after[tab] != expected[tab]] == []
    assert left_open == expected["History"]
    assert [tab for tab in TABS if after[tab] == before[tab]] == []
    dark = expected[TABS[0]].pixelColor(5, 300).lightness() < 128
    assert dark is (then is DARK)

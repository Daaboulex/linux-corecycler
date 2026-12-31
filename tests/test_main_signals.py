from __future__ import annotations

import os
import signal
import subprocess
import sys

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QWidget

from corecycler.main import _install_signal_handlers

STOPS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

APP = """
import signal, sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget

from corecycler.gui import main_window
from corecycler.main import main


class Window(QWidget):
    def show_style_fallback(self, _problem):
        QTimer.singleShot(0, self.leave)

    def leave(self):
        {leave}

    def stop_tests(self):
        print("tests stopped", flush=True)

    def closeEvent(self, _event):
        print("closed", flush=True)


main_window.MainWindow = Window
sys.argv = ["corecycler"]
sys.exit(main())
"""


@pytest.fixture
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def restored_handlers():
    previous = {number: signal.getsignal(number) for number in STOPS}
    yield
    for number, handler in previous.items():
        signal.signal(number, handler)


class Window(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.database_open = True

    def closeEvent(self, event) -> None:
        self.database_open = False
        event.accept()


class App:
    def __init__(self, window: Window, qapp: QApplication) -> None:
        self.window = window
        self.qapp = qapp

    def quit(self) -> None:
        self.window.close()
        self.qapp.exit()


@pytest.mark.req("GUI.SIGNAL_QUIT")
@pytest.mark.parametrize(
    ("leave", "said"),
    [
        ("signal.raise_signal(signal.SIGTERM)", ["tests stopped", "closed", "tests stopped"]),
        ("self.close()", ["closed", "tests stopped"]),
    ],
    ids=["a stop signal", "the window closes"],
)
def test_the_app_stops_its_window_s_tests_on_a_stop_signal_and_at_every_exit(tmp_path, leave, said):
    env = os.environ | {
        "HOME": str(tmp_path),
        "PYTHONPATH": os.pathsep.join(sys.path),
        "QT_QPA_PLATFORM": "offscreen",
    }
    app = [sys.executable, "-c", APP.format(leave=leave)]
    ran = subprocess.run(app, env=env, capture_output=True, text=True, timeout=60)
    assert (ran.returncode, ran.stdout.splitlines()) == (0, said), ran.stderr


@pytest.mark.req("GUI.SIGNAL_QUIT")
@pytest.mark.parametrize("number", STOPS)
def test_a_stop_signal_during_a_slot_closes_the_window_after_the_slot(qapp, restored_handlers, number):
    window = Window()
    window.show()
    cleaned: list[bool] = []
    seen_by_slot: list[bool] = []
    _install_signal_handlers(App(window, qapp), lambda: cleaned.append(window.database_open))

    def tick() -> None:
        signal.raise_signal(number)
        seen_by_slot.append(window.database_open)

    deadline = QTimer()
    deadline.setSingleShot(True)
    deadline.timeout.connect(qapp.exit)
    deadline.start(5000)
    QTimer.singleShot(0, tick)
    qapp.exec()
    deadline.stop()

    assert seen_by_slot == [True]
    assert cleaned == [True]
    assert window.database_open is False

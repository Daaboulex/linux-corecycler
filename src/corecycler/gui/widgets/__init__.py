"""Shared GUI widgets and small table helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from corecycler.gui.style import wear

if TYPE_CHECKING:
    from collections.abc import Sequence

    from PySide6.QtGui import QResizeEvent

LABEL_WIDTH = 120  # equivalent-mutant: a pixel either way keeps the window in the tile and every name whole


def table_item(text: str, alignment: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignLeft) -> QTableWidgetItem:
    """A cell with its text on the given side, on the middle line of its row."""
    item = QTableWidgetItem(text)
    item.setTextAlignment(alignment | Qt.AlignmentFlag.AlignVCenter)
    return item


def data_table(name: str, columns: Sequence[str]) -> QTableWidget:
    """A table a screen reader can name, one line to a row, whose columns are measured over all its rows. The Tab key
    passes it, and the arrow keys move inside it."""
    table = QTableWidget(0, len(columns))
    table.setWordWrap(False)
    table.setHorizontalHeaderLabels(columns)
    table.setAccessibleName(name)
    table.setTabKeyNavigation(False)
    table.horizontalHeader().setResizeContentsPrecision(-1)  # equivalent-mutant(change constant): below 0 is all rows
    return table


def fit_columns(table: QTableWidget, *wide: int) -> None:
    """Give each column the width of what it says in the rows it has now, and of its head with the arrow of the order
    where the table shows one; the wide ones share what is left. A column left to fit itself is measured over all rows
    for every cell that is set."""
    header = table.horizontalHeader()
    for column in range(table.columnCount()):
        if column in wide:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        else:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            table.resizeColumnToContents(column)


class _PassedByTheWheel(QObject):
    def eventFilter(self, field: QWidget, event: QEvent) -> bool:
        if event.type() != QEvent.Type.Wheel or field.hasFocus():
            return False
        event.ignore()
        return True


def let_the_wheel_pass(field: QWidget) -> None:
    """The wheel over a field scrolls the page behind it, and changes the field's value only while it is in use."""
    field.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    field.installEventFilter(_PassedByTheWheel(field))


def labelled(text: str, widget: QWidget) -> QLabel:
    """The label of a field, tied to it: on Linux a drop-down is named to a screen reader by its label alone."""
    label = QLabel(text)
    label.setBuddy(widget)
    return label


def copyable(text: str) -> QLabel:
    """A line whose text the mouse selects, so a reason or a command in it is copied instead of typed off."""
    line = QLabel(text)
    line.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return line


class WholeLine(QLabel):
    """A line that wraps, can be copied and keeps the height its text needs: where room is short, a layout cuts any
    other wrapped label."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setWordWrap(True)

    def setText(self, text: str) -> None:
        super().setText(text)
        self._keep_its_height()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)  # equivalent-mutant: a label has nothing of its own to do there
        self._keep_its_height()

    def _keep_its_height(self) -> None:
        self.setMinimumHeight(0)  # equivalent-mutant(change constant): a label asks for its minimum or more
        self.setMinimumHeight(self.heightForWidth(self.width()))


def spoken(seconds: float) -> str:
    total = round(seconds)
    if total < 60:
        return ""
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return " ".join(f"{count} {unit}" for count, unit in ((hours, "h"), (minutes, "min"), (secs, "s")) if count)


def note(text: str) -> QLabel:
    shown = QLabel(text)
    shown.setWordWrap(True)
    wear(shown, "color: $COLOR_TEXT_DIM;")
    return shown


def setting_grid() -> QGridLayout:
    grid = QGridLayout()
    grid.setVerticalSpacing(12)
    grid.setColumnMinimumWidth(0, LABEL_WIDTH)
    grid.setColumnStretch(1, 1)
    return grid


def add_setting(grid: QGridLayout, row: int, label: str, widget: QWidget, unit: str, about: str) -> None:
    widget.setAccessibleName(label)
    let_the_wheel_pass(widget)
    name = labelled(label, widget)
    name.setWordWrap(True)
    name.setMinimumHeight(widget.sizeHint().height())
    grid.addWidget(name, row, 0, Qt.AlignmentFlag.AlignTop)
    field = QVBoxLayout()
    field.setSpacing(2)
    line = QHBoxLayout()
    line.addWidget(widget)
    if unit:
        shown = QLabel(unit)
        shown.setWordWrap(True)
        line.addWidget(shown)
        if unit == "s":

            def say(seconds: float, shown: QLabel = shown) -> None:
                shown.setText(f"s ({said})" if (said := spoken(seconds)) else "s")

            widget.valueChanged.connect(say)
            say(widget.value())
    line.addStretch(1)
    field.addLayout(line)
    field.addWidget(note(about))
    grid.addLayout(field, row, 1)

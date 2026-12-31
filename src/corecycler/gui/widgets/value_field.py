from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QSpinBox

from corecycler.gui.widgets import let_the_wheel_pass


class ValueField(QSpinBox):
    """A value to set, or none yet: a field no reading filled and nobody typed into shows 0 and holds nothing, so what
    writes or saves the fields never takes that 0 for a value."""

    changed = Signal()

    def __init__(self, name: str, low: int, high: int) -> None:
        super().__init__()
        self._empty = True
        self._typed_over_nothing = False
        self.setAccessibleName(name)
        let_the_wheel_pass(self)
        self.setRange(low, high)
        self.valueChanged.connect(self._took_a_value)
        self.lineEdit().textEdited.connect(self._typed)
        self.editingFinished.connect(self._left)

    def held(self) -> int | None:
        return None if self._empty else self.value()

    def hold(self, value: int | None) -> None:
        self.setValue(value or 0)
        self._empty = value is None
        self.changed.emit()

    def _took_a_value(self, value: int) -> None:
        """Qt also tells of the value it had when Enter is pressed, which chooses nothing in a field that holds none."""
        self._empty = self._empty and value == 0
        self.changed.emit()

    def _typed(self, text: str) -> None:
        """A whole number typed is chosen, also a 0 over the 0 shown for nothing, which changes no value. Erased again
        before the field is left, the field holds nothing as before; one that holds another value shows it again once
        it is left, so it stays chosen."""
        if _whole_number(text):
            if self._empty:
                self._empty, self._typed_over_nothing = False, True
            self.changed.emit()
        elif self._typed_over_nothing and self.value() == 0:
            self._empty, self._typed_over_nothing = True, False
            self.changed.emit()

    def _left(self) -> None:
        self._typed_over_nothing = False


def _whole_number(text: str) -> bool:
    try:
        int(text)
    except ValueError:
        return False
    return True

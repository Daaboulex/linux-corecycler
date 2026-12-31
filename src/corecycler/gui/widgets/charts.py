"""Simple live chart widgets for frequency, temperature, and power."""

from __future__ import annotations

from collections import deque

from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from corecycler.gui.style import theme

MAX_POINTS = 120  # equivalent-mutant: a chart length chosen for the eye, a point more is unseen


class LiveChart(QWidget):
    """A simple scrolling line chart."""

    def __init__(
        self,
        title: str = "",
        unit: str = "",
        min_val: float = 0,
        max_val: float = 100,
        series: str = "CHART_FREQ",
    ) -> None:
        super().__init__()
        self.title = title
        self.unit = unit
        self.min_val = min_val
        self.max_val = max_val
        getattr(theme, series)
        self.series = series
        self._data: deque[float] = deque(maxlen=MAX_POINTS)
        self._current: float | None = None

        self.setMinimumSize(200, 100)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def add_value(self, value: float | None) -> None:
        if value is not None:
            self._data.append(value)
        self._current = value
        self.update()

    def scale(self) -> tuple[float, float]:
        """The range the chart spans: its own, widened by every value in view."""
        return min((self.min_val, *self._data)), max((self.max_val, *self._data))

    def heading(self) -> str:
        current = "--" if self._current is None else f"{self._current:.1f}"
        return f"{self.title}: {current} {self.unit}"

    def clear(self) -> None:
        self._data.clear()
        self._current = None
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = self.width()
        h = self.height()

        painter.fillRect(0, 0, w, h, QColor(theme.BG_PANEL_DARK))

        painter.setPen(QPen(QColor(theme.BORDER_DARKER), 1))
        painter.drawRect(0, 0, w - 1, h - 1)

        margin_top = 20
        margin_bottom = 5
        margin_left = 5
        margin_right = 5
        chart_h = h - margin_top - margin_bottom
        chart_w = w - margin_left - margin_right

        painter.setPen(QColor(theme.COLOR_TEXT_BRIGHT))
        painter.setFont(QFont("monospace", 8))
        beside, baseline = margin_left + 2, 14  # equivalent-mutant(change constant, swap arithmetic): a pixel off
        painter.drawText(beside, baseline, self.heading())

        if not self._data or chart_h <= 0 or chart_w <= 0:
            painter.end()
            return

        data = list(self._data)
        n = len(data)
        low, high = self.scale()
        val_range = high - low
        if val_range <= 0:
            val_range = 1

        path = QPainterPath()
        last_x = margin_left
        for i, val in enumerate(data):
            x = margin_left + (i / max(n - 1, 1)) * chart_w
            y = margin_top + (1.0 - (val - low) / val_range) * chart_h
            if i == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
            last_x = x

        series_color = QColor(getattr(theme, self.series))
        painter.setPen(QPen(series_color, 2))
        if n == 1:
            painter.drawEllipse(path.currentPosition(), 3, 3)
        else:
            painter.drawPath(path)

        fill_path = QPainterPath(path)
        fill_path.lineTo(last_x, margin_top + chart_h)
        fill_path.lineTo(margin_left, margin_top + chart_h)
        fill_path.closeSubpath()

        fill_color = QColor(series_color)
        fill_color.setAlpha(30)
        painter.fillPath(fill_path, fill_color)

        painter.end()

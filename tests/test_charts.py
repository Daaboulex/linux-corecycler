"""LiveChart widget: data handling and paint under empty/single/degenerate ranges."""

from __future__ import annotations

import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.gui.style import theme


def _chart(**kw):
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from corecycler.gui.widgets.charts import LiveChart

    return LiveChart(**kw)


class TestLiveChart:
    @pytest.mark.req("T22.monitor.charts")
    def test_the_heading_shows_no_value_until_one_is_read_and_again_after_a_missed_read(self):
        c = _chart(title="Tctl", unit="C", min_val=0, max_val=100)
        assert c.heading() == "Tctl: -- C"
        c.add_value(61.0)
        assert c.heading() == "Tctl: 61.0 C"
        c.add_value(None)
        assert (c.heading(), list(c._data)) == ("Tctl: -- C", [61.0])

    @pytest.mark.req("T22.monitor.charts")
    def test_the_name_and_the_reading_are_written_above_the_line(self):
        def above(chart):
            chart.resize(200, 100)
            return chart.grab().toImage().copy(0, 0, 200, 18)

        unread, read = _chart(title="Tctl", unit="C"), _chart(title="Tctl", unit="C")
        read.add_value(61.0)
        assert above(unread) != above(_chart(title="Vcore", unit="C"))
        assert above(unread) != above(read)

    def test_add_value_tracks_current(self):
        c = _chart(title="Freq", unit="MHz", min_val=0, max_val=6000)
        c.add_value(5200)
        assert c._current == 5200
        assert list(c._data) == [5200]

    def test_ring_buffer_bounded(self):
        from corecycler.gui.widgets.charts import MAX_POINTS

        c = _chart(max_val=100)
        for i in range(MAX_POINTS + 50):
            c.add_value(i)
        assert len(c._data) == MAX_POINTS

    def test_clear_resets(self):
        c = _chart()
        c.add_value(10)
        c.clear()
        assert not c._data
        assert c.heading().endswith(": -- ")

    @pytest.mark.req("T22.monitor.charts")
    def test_a_value_outside_the_scale_widens_it_while_it_is_in_view(self):
        from corecycler.gui.widgets.charts import MAX_POINTS

        c = _chart(min_val=0.5, max_val=250)
        assert c.scale() == (0.5, 250)
        c.add_value(0.2)
        c.add_value(312.0)
        assert c.scale() == (0.2, 312.0)
        for _ in range(MAX_POINTS - 1):
            c.add_value(100.0)
        assert c.scale() == (0.5, 312.0)
        c.add_value(100.0)
        assert c.scale() == (0.5, 250)

    @pytest.mark.req("T22.monitor.charts")
    def test_the_line_is_drawn_on_the_widened_scale_never_flat_on_the_edge(self):
        def drawn(low, high):
            c = _chart(min_val=low, max_val=high)
            c.resize(200, 100)
            for value in (-8.0, 260.0, 312.0, 290.0):
                c.add_value(value)
            return c.grab().toImage()

        assert drawn(0, 250) == drawn(-8.0, 312.0)
        assert drawn(0, 250) != drawn(-8.0, 400.0)

    @pytest.mark.req("T22.monitor.charts")
    def test_the_line_runs_from_the_bottom_at_the_lowest_value_to_the_top_at_the_highest(self):
        from PySide6.QtGui import QColor

        c = _chart(min_val=40, max_val=60)
        c.resize(200, 100)
        for value in (40, 60):
            c.add_value(value)
        shot, line = c.grab().toImage(), QColor(theme.CHART_FREQ)

        def height(x):
            def unlike(y):
                seen = shot.pixelColor(x, y)
                return sum(abs(a - b) for a, b in zip(seen.getRgb(), line.getRgb(), strict=True))

            return min(range(shot.height()), key=unlike)

        assert [height(x) for x in (10, 100, 190)] == [pytest.approx(y, abs=3) for y in (93, 58, 22)]

    def test_paint_empty_does_not_crash(self):
        c = _chart()
        c.resize(200, 100)
        c.grab()

    def test_paint_single_point(self):
        c = _chart(min_val=0, max_val=100)
        c.resize(200, 100)
        c.add_value(42)
        c.grab()

    def test_paint_many_points(self):
        c = _chart(min_val=0, max_val=100)
        c.resize(200, 100)
        for v in range(80):
            c.add_value(v)
        c.grab()

    def test_paint_degenerate_range(self):
        c = _chart(min_val=50, max_val=50)
        c.resize(200, 100)
        c.add_value(50)
        c.grab()

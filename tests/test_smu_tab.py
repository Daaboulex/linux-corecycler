"""SMUTab CO write UI: profile clamping, tuner lock, live updates, round-trip.

The reported crash lived here; these exercise the write-path guards and the
clamp/adjust warnings that keep a hostile profile from silently writing.
"""

from __future__ import annotations

import sys as _sys
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.engine.topology import CPUTopology, PhysicalCore
from corecycler.gui import smu_tab
from corecycler.gui.style import theme


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _topo():
    topo = CPUTopology(model_name="Test 8C", family=26, model=0x44, physical_cores=8, ccds=2)
    for cid in range(8):
        topo.cores[cid] = PhysicalCore(core_id=cid, ccd=0 if cid < 4 else 1, ccx=None, logical_cpus=(cid, cid + 8))
    return topo


def _tab():
    _qapp()
    from corecycler.gui.smu_tab import SMUTab

    return SMUTab(_topo())


def _writable_tab():
    tab = _tab()
    tab._smu = MagicMock()
    tab._smu.get_curve_shaper.return_value = None
    tab._refresh_writes()
    assert tab._set_changed_btn.isEnabled()
    return tab


class TestProfileLoad:
    def test_valid_profile_populates_spinboxes(self):
        tab = _tab()
        tab.set_co_profile({0: -20, 1: -30, 7: -10})
        assert tab._spinboxes[0].value() == -20
        assert tab._spinboxes[7].value() == -10

    def test_out_of_range_offset_is_clamped_and_warns(self):
        tab = _tab()
        with patch("corecycler.gui.smu_tab.QMessageBox.warning") as warn:
            tab.set_co_profile({0: -200})
        assert tab._spinboxes[0].value() == tab._commands.co_range[0]
        assert warn.called

    def test_offset_for_absent_core_warns(self):
        tab = _tab()
        with patch("corecycler.gui.smu_tab.QMessageBox.warning") as warn:
            tab.set_co_profile({0: -10, 999: -10})
        assert warn.called
        assert tab._spinboxes[0].value() == -10


class TestTunerLock:
    def test_tuner_running_disables_writes(self):
        tab = _tab()
        tab._smu = MagicMock()
        tab._smu.is_available.return_value = True
        tab.set_tuner_running(True)
        assert tab._tuner_active is True
        assert not tab._set_changed_btn.isEnabled()
        assert not tab._reset_btn.isEnabled()
        for spin in tab._spinboxes.values():
            assert not spin.isEnabled()

    def test_tuner_stopped_reenables_writes(self):
        tab = _tab()
        tab._smu = MagicMock()
        tab._smu.is_available.return_value = True
        tab._smu.has_backup.return_value = False
        tab._smu.get_co_offset.return_value = -7
        tab._smu.commands.get_curve_shaper_cmd = None
        tab.set_tuner_running(True)
        assert tab._table.item(0, 2).text() == "--"
        tab.set_tuner_running(False)
        assert tab._tuner_active is False
        assert tab._set_changed_btn.isEnabled()
        assert not tab._restore_btn.isEnabled()
        assert tab._table.item(0, 2).text() == "-7"
        for spin in tab._spinboxes.values():
            assert spin.isEnabled()


class TestLiveUpdate:
    @pytest.mark.req("T22.F1")
    @pytest.mark.parametrize(("read", "shown"), [(-37, "-37"), (None, "unreadable")])
    def test_a_tuner_update_shows_the_co_read_from_the_cpu_never_the_tuner_s_value(self, read, shown):
        tab = _tab()
        tab._smu = MagicMock()
        tab._smu.get_co_offset.return_value = read
        tab._smu.core_map_error = None
        tab.read_core(3)
        tab._smu.get_co_offset.assert_called_once_with(3)
        assert tab._table.item(tab._core_row_map()[3], 2).text() == shown

    def test_without_a_driver_a_tuner_update_reads_nothing(self):
        tab = _tab()
        tab._smu = None
        tab.read_core(3)
        assert tab._table.item(tab._core_row_map()[3], 2).text() == "--"

    def test_core_row_map_matches_sorted_cores(self):
        tab = _tab()
        assert tab._core_row_map() == {cid: cid for cid in range(8)}


class TestReadBack:
    def test_read_all_shows_err_on_failed_read(self):
        tab = _tab()
        tab._smu = MagicMock()
        tab._smu.get_co_offset.return_value = None
        tab._smu.commands.get_curve_shaper_cmd = None
        tab._fill_from_cpu()
        assert tab._table.item(0, 2).text() == "unreadable"


class TestCoreMapRefusal:
    def test_map_error_disables_co_controls_and_reads(self, monkeypatch):
        import corecycler.gui.smu_tab as st
        from corecycler.smu.driver import SMUResponse

        monkeypatch.setattr(st.RyzenSMU, "is_available", staticmethod(lambda *a, **k: True))
        monkeypatch.setattr(
            st.RyzenSMU,
            "_send_command",
            lambda self, cmd, args=(0,) * 6: SMUResponse(success=False, args=(0,) * 6, raw=b""),
        )
        _qapp()
        topo = CPUTopology(model_name="Test", family=26, model=0x44, physical_cores=6, ccds=1)
        for cid in range(6):
            topo.cores[cid] = PhysicalCore(core_id=cid, ccd=0, ccx=None, logical_cpus=(cid,))
        tab = st.SMUTab(topo)
        assert tab._smu is not None
        assert tab._smu.core_map_error is not None
        assert not tab._set_changed_btn.isEnabled()
        assert not tab._reset_btn.isEnabled()
        assert not tab._backup_btn.isEnabled()
        assert "Writes are off: " in tab._range_label.text()
        assert tab._gen_label.text().startswith("CPU generation Zen ")
        tab._fill_from_cpu()
        assert tab._table.item(0, 2).text() == "--"


class TestPlainWords:
    ACRONYMS = frozenset({"CCD", "CO", "CPU", "BIOS", "SMU", "JSON"})

    @pytest.mark.req("UI2")
    def test_no_visible_text_keeps_a_code_name(self):
        import re

        from PySide6.QtWidgets import QAbstractButton, QGroupBox, QLabel

        tab = _tab()
        texts = [w.text() for w in tab.findChildren(QLabel) + tab.findChildren(QAbstractButton)]
        texts += [w.title() for w in tab.findChildren(QGroupBox)]
        texts += [tab._table.horizontalHeaderItem(c).text() for c in range(tab._table.columnCount())]
        for text in texts:
            assert "_" not in text.replace("ryzen_smu", ""), text
            shouting = set(re.findall(r"\b[A-Z][A-Z0-9]+\b", text)) - self.ACRONYMS
            assert not shouting, text

    @pytest.mark.parametrize(
        ("name", "said"),
        [("ZEN5_GRANITE_RIDGE", "Zen 5 Granite Ridge"), ("ZEN3D_WARHOL", "Zen 3D Warhol"), ("UNKNOWN", "Unknown")],
    )
    def test_a_generation_is_named_as_amd_names_it(self, name, said):
        from corecycler.gui.smu_tab import generation_text
        from corecycler.smu.commands import CPUGeneration

        assert generation_text(CPUGeneration[name]) == said

    def test_a_profile_s_source_is_named_in_the_banner(self):
        tab = _writable_tab()
        tab.set_co_profile({0: -5})
        assert (
            tab._profile_banner.text()
            == "Values from a tuning session are in Value to set. Press Set changed to write them."
        )


@pytest.mark.req("S1.load.shaper")
def test_a_curve_shaper_proven_with_the_values_is_filled_in_beside_them_and_the_banner_names_both_buttons():
    tab = _writable_tab()
    bands = ((0, 0, 0), (-30, -27, -12), (0, 0, 0), (0, 0, 0), (0, 0, -2))
    tab.set_co_profile({0: -5})
    tab.set_shaper_profile(bands)
    assert tab._spinboxes[0].value() == -5
    assert tuple(tuple(spin.value() for spin in spins) for spins in tab._shaper_spins) == bands
    assert not tab._profile_banner.isHidden()
    assert tab._profile_banner.text() == (
        "Values and Curve Shaper of a tuning session are filled in. Write both: Set changed and Write Shaper."
    )
    assert tab._profile_banner.minimumSizeHint().width() < tab._profile_banner.sizeHint().width()


@pytest.mark.req("S1.load.shaper")
def test_a_curve_shaper_the_cpu_already_runs_leaves_only_the_values_to_write():
    tab = _writable_tab()
    tab._smu.get_curve_shaper.return_value = ((0, 0, 0),) * 5
    tab._shaper_spins[1][0].setValue(-7)
    tab.set_co_profile({0: -5})
    tab.set_shaper_profile(((0, 0, 0),) * 5)
    assert tab._shaper_spins[1][0].value() == 0
    assert tab._profile_banner.text().endswith("Press Set changed to write them.")
    tab._written("Set changed")
    assert tab._profile_banner.isHidden()


@pytest.mark.req("S1.load.shaper")
@pytest.mark.parametrize("supported", [True, False])
def test_where_no_curve_shaper_can_be_written_the_one_the_values_were_proven_with_is_only_named(supported):
    tab = _writable_tab()
    tab._commands = replace(tab._commands, set_curve_shaper_cmd=None) if supported else None
    tab._refresh_writes()
    press = "Press Set changed to write them." if supported else "They cannot be written now."
    tab.set_co_profile({0: -5})
    tab.set_shaper_profile(((0, 0, 0), (-30, -27, -12), (0, 0, 0), (0, 0, 0), (0, 0, 0)))
    assert tab._profile_banner.text() == (
        f"Values from a tuning session are in Value to set. {press} "
        "They were proven with a Curve Shaper that cannot be written here: "
        "Min 0/0/0, Low -30/-27/-12, Medium 0/0/0, High 0/0/0, Max 0/0/0."
    )
    said = tab._profile_banner.text()
    tab._refresh_writes()
    assert tab._profile_banner.text() == said
    tab._written("Set changed")
    assert tab._profile_banner.isHidden()
    tab.set_co_profile({0: -5})
    tab.set_shaper_profile(((0, 0, 0),) * 5)
    assert tab._profile_banner.text().endswith(press)


def test_the_curve_optimizer_tab_opens_the_smu_to_write_and_a_reader_that_maps_the_cores_as_it_does(monkeypatch):
    from corecycler.gui import smu_tab
    from corecycler.smu.driver import RyzenSMU

    monkeypatch.setattr(RyzenSMU, "is_available", staticmethod(lambda *a, **k: True))
    monkeypatch.setattr(smu_tab, "core_map_blocked", lambda smu: None)
    tab = _tab()
    assert (tab.smu.writes, tab.smu_reader.writes) == (True, False)
    mapped = (tab.smu.core_map, tab.smu.core_map_error)
    assert (tab.smu_reader.core_map, tab.smu_reader.core_map_error) == mapped != (None, None)


@pytest.mark.parametrize("known", [False, True])
def test_a_tab_before_the_topology_is_known_or_without_the_driver_holds_no_smu_to_read_or_write(monkeypatch, known):
    _qapp()
    from corecycler.gui.smu_tab import SMUTab
    from corecycler.smu.driver import RyzenSMU

    monkeypatch.setattr(RyzenSMU, "is_available", staticmethod(lambda *a, **k: False))
    tab = SMUTab(_topo() if known else None)
    assert (tab.smu, tab.smu_reader) == (None, None)


@pytest.mark.parametrize(("shaper", "writes"), [(None, False), (0xA6, True)])
def test_a_tab_whose_cpu_has_no_curve_optimizer_opens_the_smu_to_write_only_a_curve_shaper(monkeypatch, shaper, writes):
    from corecycler.gui import smu_tab
    from corecycler.smu.driver import RyzenSMU

    monkeypatch.setattr(RyzenSMU, "is_available", staticmethod(lambda *a, **k: True))
    listed = smu_tab.get_commands
    monkeypatch.setattr(smu_tab, "get_commands", lambda gen: replace(listed(gen), set_curve_shaper_cmd=shaper))
    _qapp()
    matisse = CPUTopology(model_name="AMD Ryzen 9 3900X 12-Core Processor", family=23, model=0x71, physical_cores=2)
    for cid in range(2):
        matisse.cores[cid] = PhysicalCore(core_id=cid, ccd=0, ccx=None, logical_cpus=(cid, cid + 2))
    tab = smu_tab.SMUTab(matisse)
    assert (tab.smu.writes, tab.smu_reader.writes) == (writes, False)


@pytest.mark.req("UI5.greyed")
@pytest.mark.parametrize(
    ("shaper", "tuning", "typeable"),
    [(None, False, False), (0xA6, False, True), (0xA6, True, False)],
    ids=["no shaper on this cpu", "a shaper to write", "the tuner runs"],
)
def test_a_curve_shaper_field_can_be_typed_into_only_where_the_shaper_can_be_written(
    monkeypatch, shaper, tuning, typeable
):
    from corecycler.gui import smu_tab
    from corecycler.smu.driver import RyzenSMU

    monkeypatch.setattr(RyzenSMU, "is_available", staticmethod(lambda *a, **k: True))
    listed = smu_tab.get_commands
    monkeypatch.setattr(smu_tab, "get_commands", lambda gen: replace(listed(gen), set_curve_shaper_cmd=shaper))
    _qapp()
    tab = smu_tab.SMUTab(_topo())
    tab.set_tuner_running(tuning)
    fields = [spin for row in tab._shaper_spins for spin in row]
    assert fields
    assert {spin.isEnabled() for spin in fields} == {typeable}
    assert (tab._shaper_write_btn.isEnabled(), tab._shaper_zero_btn.isEnabled()) == (typeable, typeable)


@pytest.mark.req("UI5.greyed")
def test_without_the_driver_no_curve_shaper_field_can_be_typed_into_and_an_offset_still_can_for_a_file():
    tab = _tab()
    assert tab.smu is None
    assert not [spin for row in tab._shaper_spins for spin in row if spin.isEnabled()]
    assert tab._spinboxes
    assert all(spin.isEnabled() for spin in tab._spinboxes.values())


@pytest.mark.req("DOC.cpus")
def test_the_generation_label_says_on_hover_how_this_cpu_s_values_are_known():
    from corecycler.smu.commands import CPUGeneration
    from corecycler.smu.cpus import known_text

    tab = _tab()
    assert tab._gen_label.text() == "CPU generation Zen 5 Granite Ridge"
    assert tab._gen_label.toolTip() == known_text(CPUGeneration.ZEN5_GRANITE_RIDGE)
    assert "Curve Shaper: measured. a 9950X3D" in tab._gen_label.toolTip()


@pytest.mark.req("DOC.cpus")
def test_a_cpu_the_tool_has_no_commands_for_shows_nothing_on_hover():
    _qapp()
    from corecycler.gui.smu_tab import SMUTab

    intel = CPUTopology(model_name="Intel Core i9", family=6, model=0xA7, physical_cores=2)
    for cid in range(2):
        intel.cores[cid] = PhysicalCore(core_id=cid, ccd=0, ccx=None, logical_cpus=(cid,))
    assert SMUTab(intel)._gen_label.toolTip() == ""


@pytest.mark.req("SMU.bulk_proof")
def test_a_reset_of_all_the_driver_cannot_prove_sends_each_core_back_alone_and_names_the_failed(monkeypatch):
    from corecycler.gui import smu_tab

    tab = _tab()
    warned = []
    monkeypatch.setattr(smu_tab.QMessageBox, "warning", lambda *said: warned.append(said[1:]))
    tab._fill_from_cpu = lambda: None
    tab._smu = MagicMock()
    tab._smu.reset_all_co.return_value = True
    tab._set_zero()
    assert not tab._smu.put_back_co_offset.called
    assert warned == []
    tab._smu.reset_all_co.return_value = False
    tab._smu.put_back_co_offset.side_effect = lambda core, value: core != 1
    tab._set_zero()
    assert len(tab._spinboxes) > 2
    assert [sent.args for sent in tab._smu.put_back_co_offset.call_args_list] == [(core, 0) for core in tab._spinboxes]
    assert not tab._smu.set_co_offset.called
    assert warned == [("Write failed", "These cores could not be set to 0: [1].")]


@pytest.mark.req("UI5.compact")
def test_the_per_core_table_is_as_wide_as_its_columns_and_every_button_as_wide_as_its_label():
    from PySide6.QtWidgets import QPushButton

    tab = _tab()
    tab.resize(1100, 760)
    tab.show()
    for _ in range(5):
        _qapp().processEvents()
    table = tab._table

    columns = sum(table.columnWidth(column) for column in range(table.columnCount()))
    assert columns == table.horizontalHeader().length()
    assert table.width() == columns + 2 * table.frameWidth() + table.verticalScrollBar().sizeHint().width()
    assert table.x() == tab._fill_btn.x()
    assert table.width() < tab.width() // 2
    assert table.columnWidth(3) >= table.cellWidget(0, 3).sizeHint().width()
    header = table.horizontalHeader()
    assert [table.columnWidth(column) for column in range(table.columnCount())] == [
        max(table.sizeHintForColumn(column), header.sectionSizeHint(column)) for column in range(table.columnCount())
    ]
    spelled = table.horizontalHeader().fontMetrics()
    for column in range(table.columnCount()):
        assert table.columnWidth(column) >= spelled.horizontalAdvance(table.horizontalHeaderItem(column).text())
    stretched = [
        b.text() for b in tab.findChildren(QPushButton) if b.isVisibleTo(tab) and b.width() > b.sizeHint().width()
    ]
    assert stretched == []


def standing_out(fields: dict) -> dict:
    """The fields whose picture holds the colour of what is active, which no other text of a field has."""
    marked = {}
    for name, field in fields.items():
        shot = field.grab().toImage()
        spots = ((x, y) for x in range(shot.width()) for y in range(shot.height()))
        if any(shot.pixelColor(x, y).name() == theme.COLOR_ACTIVE for x, y in spots):
            marked[name] = field.value()
    return marked


@pytest.mark.req("UI5.changed")
def test_a_value_to_set_stands_out_until_the_cpu_runs_it_and_not_while_it_is_locked(monkeypatch):
    now = dict.fromkeys(range(8), 0) | {0: -10, 1: -20}
    smu = MagicMock()
    smu.get_co_offset.side_effect = now.get
    smu.set_co_offset.side_effect = lambda core, value: now.update({core: value}) or True
    monkeypatch.setattr(smu_tab, "core_map_blocked", lambda _smu: None)
    monkeypatch.setattr(smu_tab, "shaper_read", lambda _smu: (None, "unreadable"))
    tab = _tab()
    fields = tab._spinboxes
    fields[3].setValue(-5)
    assert standing_out(fields) == {}
    tab._smu = smu
    tab._fill_from_cpu()
    assert standing_out(fields) == {}
    fields[1].setValue(-25)
    assert standing_out(fields) == {1: -25}
    fields[1].setValue(-20)
    assert standing_out(fields) == {}
    fields[0].setValue(-15)
    fields[0].setEnabled(False)
    assert standing_out(fields) == {}
    fields[0].setEnabled(True)
    assert standing_out(fields) == {0: -15}
    tab._set_changed({0: -15})
    assert (now[0], standing_out(fields)) == (-15, {})
    now[1] = None
    tab._read_now()
    assert standing_out(fields) == {1: -20}
    fewer = _topo()
    for core in range(2, 8):
        del fewer.cores[core]
    tab.set_topology(fewer)
    assert (sorted(tab._spinboxes), standing_out(tab._spinboxes)) == ([0, 1], {})
    tab._spinboxes[1].setValue(-3)
    assert standing_out(tab._spinboxes) == {1: -3}


@pytest.mark.req("UI5.changed")
def test_a_curve_shaper_value_stands_out_only_against_a_shaper_the_cpu_was_read_to_run(monkeypatch):
    read = [(((0, 0, 0), (0, 0, 0), (0, -4, 0), (0, 0, 0), (0, 0, 0)), "read"), (None, "unreadable")]
    monkeypatch.setattr(smu_tab, "shaper_read", lambda _smu: read[0])
    tab = _tab()
    fields = {(row, column): spin for row, spins in enumerate(tab._shaper_spins) for column, spin in enumerate(spins)}
    for field in fields.values():
        field.setEnabled(True)
    fields[0, 0].setValue(-3)
    assert standing_out(fields) == {}
    tab._fill_shaper(tab._read_shaper())
    assert (fields[2, 1].value(), standing_out(fields)) == (-4, {})
    fields[2, 1].setValue(-6)
    fields[4, 2].setValue(2)
    assert standing_out(fields) == {(2, 1): -6, (4, 2): 2}
    read.pop(0)
    tab._read_shaper()
    assert standing_out(fields) == {}


@pytest.mark.req("UI5.changed")
def test_a_read_that_changes_nothing_dresses_no_field_again(monkeypatch):
    dressed, wear = [], smu_tab.wear
    monkeypatch.setattr(smu_tab, "wear", lambda field, sheet: dressed.append(field) or wear(field, sheet))
    monkeypatch.setattr(smu_tab, "core_map_blocked", lambda _smu: None)
    monkeypatch.setattr(smu_tab, "shaper_read", lambda _smu: (((0, 0, 0),) * 5, "read"))
    tab = _tab()
    tab._smu = MagicMock()
    tab._smu.get_co_offset.side_effect = lambda _core: -10
    tab._fill_from_cpu()
    tab._spinboxes[1].setValue(-25)
    dressed.clear()
    tab._read_now()
    assert dressed == []


@pytest.mark.req("UI5.changed")
def test_set_changed_says_what_it_writes_and_why_it_is_off():
    tab = _tab()
    said = [tab._set_changed_btn.toolTip()]
    for running in (True, False):
        tab.set_tuner_running(running)
        said.append(tab._set_changed_btn.toolTip())
    writes = "Writes each core whose Value to set differs from Now on the CPU"
    assert said == [writes, "Off while the Auto-Tuner runs", writes]

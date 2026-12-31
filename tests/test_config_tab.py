"""ConfigTab: the presets, the program's own choices, the cores and the profile round trip."""

from __future__ import annotations

import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.config.settings import TestProfile
from corecycler.engine.backends import available_backends, get_backend, load_all
from corecycler.engine.backends.base import StressMode
from corecycler.engine.topology import CPUTopology, PhysicalCore
from tests.test_backends import _YCRUNCHER_BINARIES, _ZEN4_FLAGS, _install, _on_cpu


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _topo() -> CPUTopology:
    topo = CPUTopology(model_name="Test 8C/16T", family=26, model=0x44, physical_cores=8, ccds=2)
    for cid in range(8):
        topo.cores[cid] = PhysicalCore(core_id=cid, ccd=0 if cid < 4 else 1, ccx=None, logical_cpus=(cid, cid + 8))
    return topo


def _tab():
    _qapp()
    load_all()
    from corecycler.gui.config_tab import ConfigTab

    return ConfigTab(_topo())


def _tab_of(model_name):
    _qapp()
    load_all()
    from corecycler.gui.config_tab import ConfigTab

    topo = _topo()
    topo.model_name = model_name
    return ConfigTab(topo)


def _offered(tab):
    return [tab._tests_combo.itemText(index) for index in range(tab._tests_combo.count())]


def _notes(tab):
    from PySide6.QtWidgets import QLabel

    return [label.text() for label in tab.findChildren(QLabel)]


class TestTemperatureLimit:
    @pytest.mark.req("UI5.tjmax")
    @pytest.mark.parametrize(
        ("model", "own"),
        [
            ("AMD Ryzen 7 7800X3D 8-Core Processor", 89.0),
            ("AMD Ryzen 9 5900X 12-Core Processor", 90.0),
            ("AMD Ryzen 9 9950X3D 16-Core Processor", 95.0),
        ],
    )
    def test_a_named_model_is_offered_no_limit_above_its_own_maximum_and_told_it(self, model, own):
        tab = _tab_of(model)
        assert tab._max_temp_spin.maximum() == own
        assert tab._max_temp_spin.minimum() == 50.0
        assert tab.get_profile().max_temperature == min(95.0, own)
        assert f"A test stops when the CPU gets this hot. This CPU's own maximum is {own:.0f} °C." in _notes(tab)

    @pytest.mark.req("UI5.tjmax")
    def test_a_model_the_table_does_not_name_keeps_the_whole_range_and_is_told_no_maximum(self):
        tab = _tab()
        assert (tab._max_temp_spin.minimum(), tab._max_temp_spin.maximum()) == (50.0, 115.0)
        assert tab.get_profile().max_temperature == 95.0
        assert "A test stops when the CPU gets this hot." in _notes(tab)
        assert not [text for text in _notes(tab) if "own maximum" in text]

    @pytest.mark.req("UI5.tjmax")
    def test_a_profile_s_limit_above_the_cpu_s_own_maximum_is_shown_as_that_maximum(self):
        tab = _tab_of("AMD Ryzen 7 7800X3D 8-Core Processor")
        assert tab.set_profile(TestProfile(max_temperature=95.0)) == ()
        assert tab.get_profile().max_temperature == 89.0
        assert tab.set_profile(TestProfile(max_temperature=80.0)) == ()
        assert tab.get_profile().max_temperature == 80.0
        refused = tab.set_profile(TestProfile(max_temperature=40.0))
        assert refused == ("Temperature limit: the profile has 40.0, the form would show 50.0",)
        assert tab.get_profile().max_temperature == 80.0


def _tab_with_ycruncher(tmp_path, monkeypatch, installed):
    from corecycler.engine.backends.ycruncher import YCruncherBackend

    launcher = _install(tmp_path / "yc", installed)
    _on_cpu(monkeypatch, tmp_path, "AuthenticAMD", _ZEN4_FLAGS)

    def found(self):
        self._binary = str(launcher)
        return True

    monkeypatch.setattr(YCruncherBackend, "is_available", found)
    tab = _tab()
    tab._backend_combo.setCurrentText("y-cruncher")
    return tab


class TestPresets:
    def test_default_profile_is_valid_and_standard(self):
        tab = _tab()
        p = tab.get_profile()
        assert p.test_mode == "STANDARD"
        assert p.seconds_per_core == 600
        assert p.cycle_count == 1
        assert p.max_temperature == 95.0
        assert p.cores_to_test is None

    @pytest.mark.parametrize(
        "preset,seconds,cycles,variable,idle,pause",
        [
            ("QUICK", 120, 1, False, 0, 0),
            ("STANDARD", 600, 1, False, 0, 0),
            ("THOROUGH", 1800, 2, False, 0, 5),
            ("FULL_SPECTRUM", 1200, 3, True, 60, 10),
        ],
    )
    def test_preset_applies_its_values(self, preset, seconds, cycles, variable, idle, pause):
        tab = _tab()
        tab._preset.setCurrentIndex(tab._preset.findData(preset))
        p = tab.get_profile()
        assert (p.seconds_per_core, p.cycle_count, p.variable_load) == (seconds, cycles, variable)
        assert (p.idle_stability_test, p.idle_between_cores) == (idle, pause)
        assert p.test_mode == preset

    @pytest.mark.req("UI3")
    def test_each_preset_s_line_names_its_own_values(self):
        from corecycler.gui.config_tab import PRESETS

        assert PRESETS["QUICK"].summary() == "Each core 2 min, 1 round. Finds clear errors fast and misses rare ones."
        assert PRESETS["FULL_SPECTRUM"].summary() == (
            "Each core 20 min, 3 rounds, changing load, an idle watch of 1 min after each core, 10 s between cores."
            " Adds load changes and idle time, closest to daily use."
        )

    def test_a_changed_value_shows_your_own_settings_and_back(self):
        tab = _tab()
        tab._time_spin.setValue(999)
        assert tab.get_profile().test_mode == "CUSTOM"
        assert tab._preset.currentText() == "Your own settings"
        assert tab._preset_about.text() == "Every setting below as you set it."
        tab._time_spin.setValue(120)
        assert tab.get_profile().test_mode == "QUICK"
        assert tab._preset_about.text().startswith("Each core 2 min, 1 round.")

    def test_a_setting_no_preset_holds_keeps_the_preset(self):
        tab = _tab()
        tab._max_temp_spin.setValue(90.0)
        tab._stop_on_error.setChecked(True)
        assert tab.get_profile().test_mode == "STANDARD"

    def test_choosing_your_own_settings_keeps_the_values(self):
        tab = _tab()
        tab._preset.setCurrentIndex(tab._preset.findData("CUSTOM"))
        assert tab.get_profile().seconds_per_core == 600
        assert tab.get_profile().test_mode == "STANDARD"


class TestProgram:
    def test_only_the_program_s_own_instruction_sets_are_offered(self):
        from corecycler.engine.backends import get_backend

        tab = _tab()
        for name in ("stressapptest", "y-cruncher"):
            tab._backend_combo.setCurrentText(name)
            offered = [tab._stress_mode_combo.itemData(i) for i in range(tab._stress_mode_combo.count())]
            assert offered == [mode.name for mode in get_backend(name).get_supported_modes()]

    def test_a_kept_instruction_set_stays_chosen(self):
        tab = _tab()
        tab._backend_combo.setCurrentText("y-cruncher")
        tab._stress_mode_combo.setCurrentIndex(tab._stress_mode_combo.findData("AVX2"))
        tab._backend_combo.setCurrentText("mprime")
        assert tab.get_profile().stress_mode == "AVX2"
        tab._backend_combo.setCurrentText("stressapptest")
        assert tab.get_profile().stress_mode == "SSE"

    @pytest.mark.req("NG.checked")
    def test_the_instruction_set_shows_only_for_a_program_that_lets_it_be_chosen(self):
        tab = _tab()
        shown = {}
        for name in available_backends():
            tab._backend_combo.setCurrentText(name)
            shown[name] = not tab._mode_box.isHidden()
        assert shown == {"mprime": True, "stress-ng": False, "stressapptest": False, "y-cruncher": True}

    @pytest.mark.req("NG.checked")
    def test_two_instruction_sets_are_a_choice(self, monkeypatch):
        two = [StressMode.SSE, StressMode.AVX512]
        monkeypatch.setattr(type(get_backend("stress-ng")), "get_supported_modes", lambda self: two)
        tab = _tab()
        tab._backend_combo.setCurrentText("stress-ng")
        assert not tab._mode_box.isHidden()

    @pytest.mark.req("NG.checked")
    def test_a_saved_stress_ng_profile_that_names_an_instruction_set_it_never_had_is_refused(self):
        refused = _tab().set_profile(TestProfile(backend="stress-ng", stress_mode="AVX2"))
        assert refused == ("Instruction set: the profile has 'AVX2', the form would show 'SSE'",)
        assert _tab().set_profile(TestProfile(backend="stress-ng")) == ()

    @pytest.mark.req("YC.ceiling")
    def test_the_tests_choice_shows_only_for_a_program_that_has_its_own_tests(self):
        from corecycler.engine.backends.ycruncher import ALL_TESTS, TEST_CHOICES

        tab = _tab()
        tab._backend_combo.setCurrentText("mprime")
        assert tab._tests_box.isHidden()
        assert tab.get_profile().tests is None
        tab._backend_combo.setCurrentText("y-cruncher")
        assert not tab._tests_box.isHidden()
        assert [tab._tests_combo.itemText(i) for i in range(tab._tests_combo.count())] == [n for n, _ in TEST_CHOICES]
        assert tab.get_profile().tests == list(ALL_TESTS)
        tab._tests_combo.setCurrentIndex(2)
        assert tab.get_profile().tests == ["BKT"]
        tab._backend_combo.setCurrentText("mprime")
        assert tab._tests_box.isHidden()
        assert tab.get_profile().tests is None

    @pytest.mark.req("YC.ceiling")
    def test_the_form_names_the_binary_the_instruction_set_leads_to(self, tmp_path, monkeypatch):
        tab = _tab_with_ycruncher(tmp_path, monkeypatch, _YCRUNCHER_BINARIES)
        for mode, name in (("SSE", "08-NHM ~ Ushio"), ("AVX2", "19-ZN2 ~ Kagari"), ("AVX512", "22-ZN4 ~ Kizuna")):
            tab._stress_mode_combo.setCurrentIndex(tab._stress_mode_combo.findData(mode))
            assert tab._runs_note.text() == f"y-cruncher will run {name}"
            assert not tab._runs_note.isHidden()
        tab._backend_combo.setCurrentText("stress-ng")
        assert tab._runs_note.text() == ""
        assert tab._runs_note.isHidden()

    @pytest.mark.req("YC.ceiling")
    def test_the_form_says_why_no_binary_can_start(self, tmp_path, monkeypatch):
        tab = _tab_with_ycruncher(tmp_path, monkeypatch, ("22-ZN4 ~ Kizuna",))
        tab._stress_mode_combo.setCurrentIndex(tab._stress_mode_combo.findData("SSE"))
        assert tab._runs_note.text().startswith(
            "Cannot start: no y-cruncher binary for this CPU (AuthenticAMD) within SSE in "
        )
        assert not tab._runs_note.isHidden()
        tab._stress_mode_combo.setCurrentIndex(tab._stress_mode_combo.findData("AVX512"))
        assert tab._runs_note.text() == "y-cruncher will run 22-ZN4 ~ Kizuna"

    @pytest.mark.req("YC.ceiling")
    def test_a_program_that_is_not_installed_names_no_binary(self, monkeypatch):
        from corecycler.engine.backends.ycruncher import YCruncherBackend

        monkeypatch.setattr(YCruncherBackend, "is_available", lambda self: False)
        tab = _tab()
        tab._backend_combo.setCurrentText("y-cruncher")
        assert tab._runs_note.text() == ""
        assert tab._runs_note.isHidden()

    @pytest.mark.req("YC.ceiling")
    def test_a_profile_s_tests_are_shown_and_read_back_and_none_means_every_test(self):
        from corecycler.engine.backends.ycruncher import ALL_TESTS, TEST_CHOICES

        tab = _tab()
        assert tab.set_profile(TestProfile(backend="y-cruncher", tests=["BKT"])) == ()
        assert tab.get_profile().tests == ["BKT"]
        assert tab._tests_combo.currentText() == "BKT only"
        assert _offered(tab) == [name for name, _ in TEST_CHOICES]
        assert tab.set_profile(TestProfile(backend="y-cruncher")) == ()
        assert tab.get_profile().tests == list(ALL_TESTS)

    @pytest.mark.req("YC.ceiling")
    def test_a_profile_s_own_list_of_tests_is_kept_and_only_the_last_one_stays_offered(self):
        from corecycler.engine.backends.ycruncher import TEST_CHOICES

        tab = _tab()
        assert tab.set_profile(TestProfile(backend="y-cruncher", tests=["BKT", "N63"])) == ()
        assert tab.get_profile().tests == ["BKT", "N63"]
        assert tab._tests_combo.currentText() == "BKT, N63"
        assert tab.set_profile(TestProfile(backend="y-cruncher", tests=["VT3"])) == ()
        assert _offered(tab) == [*(name for name, _ in TEST_CHOICES), "VT3"]
        assert tab.get_profile().tests == ["VT3"]

    @pytest.mark.req("YC.ceiling")
    def test_a_profile_naming_every_test_in_its_own_order_keeps_that_order(self):
        from corecycler.engine.backends.ycruncher import ALL_TESTS

        own = list(reversed(ALL_TESTS))
        tab = _tab()
        assert tab.set_profile(TestProfile(backend="y-cruncher", tests=own)) == ()
        assert tab.get_profile().tests == own

    @pytest.mark.req("YC.ceiling")
    def test_a_program_with_one_choice_of_tests_still_shows_it(self, monkeypatch):
        from corecycler.engine.backends.ycruncher import YCruncherBackend

        monkeypatch.setattr(YCruncherBackend, "test_choices", lambda self: (("Only BKT", ("BKT",)),))
        tab = _tab()
        tab._backend_combo.setCurrentText("y-cruncher")
        assert not tab._tests_box.isHidden()
        assert tab.get_profile().tests == ["BKT"]

    @pytest.mark.req("YC.ceiling")
    def test_the_form_names_no_binary_while_no_instruction_set_is_chosen(self, tmp_path, monkeypatch):
        tab = _tab_with_ycruncher(tmp_path, monkeypatch, _YCRUNCHER_BINARIES)
        tab._stress_mode_combo.blockSignals(True)
        tab._stress_mode_combo.clear()
        tab._stress_mode_combo.blockSignals(False)
        tab._show_what_runs()
        assert tab._runs_note.text() == ""
        assert tab._runs_note.isHidden()

    @pytest.mark.req("YC.ceiling")
    def test_an_installed_program_whose_settings_name_what_runs_shows_no_note(self, monkeypatch):
        from corecycler.engine.backends.stress_ng import StressNgBackend

        monkeypatch.setattr(StressNgBackend, "is_available", lambda self: True)
        tab = _tab()
        tab._backend_combo.setCurrentText("stress-ng")
        assert tab._runs_note.text() == ""
        assert tab._runs_note.isHidden()

    @pytest.mark.req("YC.ceiling")
    def test_the_tests_row_and_the_note_sit_in_their_own_rows_of_the_program_group_flush_with_the_rows_above(self):
        from PySide6.QtCore import QMargins

        tab = _tab()
        program = tab._tests_box.parentWidget().layout()
        assert program.getItemPosition(program.indexOf(tab._mode_box)) == (1, 0, 1, 2)
        assert tab._mode_box.layout().contentsMargins() == QMargins(0, 0, 0, 0)
        assert program.getItemPosition(program.indexOf(tab._tests_box)) == (4, 0, 1, 2)
        assert program.getItemPosition(program.indexOf(tab._runs_note)) == (5, 1, 1, 1)
        assert tab._tests_box.layout().contentsMargins() == QMargins(0, 0, 0, 0)

    @pytest.mark.req("UI5.tjmax", "YC.ceiling")
    def test_no_two_settings_of_a_group_share_a_cell_of_its_grid(self):
        from PySide6.QtWidgets import QGridLayout

        tab = _tab()
        for grid in tab.findChildren(QGridLayout):
            held = [grid.getItemPosition(index) for index in range(grid.count())]
            cells = [
                (row + down, column + across)
                for row, column, rows, columns in held
                for down in range(rows)
                for across in range(columns)
            ]
            assert len(cells) == len(set(cells)), f"{grid.parentWidget().objectName() or grid}: {sorted(cells)}"

    @pytest.mark.req("YC.ceiling")
    @pytest.mark.parametrize(
        ("backend", "tests"), [("y-cruncher", ["XYZ"]), ("y-cruncher", ["BKT", "XYZ"]), ("mprime", ["BKT"])]
    )
    def test_a_profile_naming_a_test_its_program_lacks_is_refused_and_the_form_stays(self, backend, tests):
        tab = _tab()
        before = tab.get_profile()
        changed = tab.set_profile(TestProfile(backend=backend, tests=tests))
        assert [line.split(":")[0] for line in changed] == ["Tests"]
        assert changed[0].startswith(f"Tests: the profile has {tests!r}, the form would show ")
        assert tab.get_profile() == before

    def test_the_fft_size_shows_only_for_a_program_that_has_one(self):
        tab = _tab()
        tab._backend_combo.setCurrentText("mprime")
        assert not tab._fft_box.isHidden()
        tab._backend_combo.setCurrentText("y-cruncher")
        assert tab._fft_box.isHidden()

    def test_an_fft_size_is_named_with_its_range(self):
        from corecycler.engine.backends.base import FFTPreset
        from corecycler.gui.config_tab import fft_label

        assert fft_label(FFTPreset.SMALLEST) == "Smallest, 4K to 21K"
        assert fft_label(FFTPreset.CUSTOM) == "Your own range"


class TestFftRange:
    def _custom(self, tab):
        tab._fft_combo.setCurrentIndex(tab._fft_combo.findData("CUSTOM"))

    def test_custom_fft_exposes_range_and_reports_it(self):
        tab = _tab()
        self._custom(tab)
        assert not tab._fft_range_widget.isHidden()
        tab._fft_min_spin.setValue(64)
        tab._fft_max_spin.setValue(512)
        p = tab.get_profile()
        assert (p.fft_preset, p.fft_min, p.fft_max) == ("CUSTOM", 64, 512)

    def test_non_custom_fft_reports_none_range(self):
        tab = _tab()
        tab._fft_combo.setCurrentIndex(tab._fft_combo.findData("SMALL"))
        p = tab.get_profile()
        assert (p.fft_preset, p.fft_min, p.fft_max) == ("SMALL", None, None)
        assert tab._fft_range_widget.isHidden()

    def test_min_above_max_is_clamped(self):
        tab = _tab()
        self._custom(tab)
        tab._fft_max_spin.setValue(256)
        tab._fft_min_spin.setValue(4096)
        assert tab._fft_max_spin.value() == 4096


class TestCores:
    def test_every_ticked_core_is_tested(self):
        tab = _tab()
        tab._core_boxes[2].setChecked(False)
        tab._core_boxes[5].setChecked(False)
        assert tab.get_profile().cores_to_test == [0, 1, 3, 4, 6, 7]

    def test_no_ticked_core_is_an_empty_choice(self):
        tab = _tab()
        for box in tab._core_boxes.values():
            box.setChecked(False)
        assert tab.get_profile().cores_to_test == []


class TestRoundTrip:
    def test_set_then_get_profile_round_trips(self):
        from corecycler.config.settings import TestProfile

        tab = _tab()
        src = TestProfile(
            backend="mprime",
            stress_mode="AVX",
            fft_preset="LARGE",
            threads=2,
            seconds_per_core=42,
            cycle_count=3,
            stop_on_error=True,
            max_temperature=88.0,
            cores_to_test=[2, 3],
            variable_load=True,
            idle_stability_test=15.0,
            idle_between_cores=7.0,
            test_mode="CUSTOM",
        )
        tab.set_profile(src)
        out = tab.get_profile()
        assert (out.backend, out.stress_mode, out.fft_preset, out.threads) == ("mprime", "AVX", "LARGE", 2)
        assert out.seconds_per_core == 42
        assert out.cycle_count == 3
        assert out.stop_on_error is True
        assert out.max_temperature == 88.0
        assert out.cores_to_test == [2, 3]
        assert out.variable_load is True
        assert int(out.idle_stability_test) == 15
        assert int(out.idle_between_cores) == 7
        assert out.test_mode == "CUSTOM"

    def test_a_stored_preset_s_values_show_that_preset(self):
        from corecycler.config.settings import TestProfile

        tab = _tab()
        tab.set_profile(TestProfile(seconds_per_core=1800, cycle_count=2, idle_between_cores=5.0, test_mode="CUSTOM"))
        assert tab.get_profile().test_mode == "THOROUGH"
        assert tab.get_profile().cores_to_test is None


class TestRefusedProfile:
    @pytest.mark.req("T23.config.load")
    def test_no_ticked_core_stays_none_through_a_refused_profile_and_through_a_saved_one(self):
        from corecycler.config.settings import TestProfile

        tab = _tab()
        for box in tab._core_boxes.values():
            box.setChecked(False)
        none_ticked = tab.get_profile()
        assert tab.set_profile(TestProfile(cycle_count=0)) != ()
        assert tab.get_profile() == none_ticked
        assert tab.set_profile(TestProfile()) == ()
        assert tab.set_profile(none_ticked) == ()
        assert tab.get_profile().cores_to_test == []

    @pytest.mark.req("T23.config.load")
    def test_a_profile_the_form_cannot_show_exactly_is_refused_and_the_form_keeps_its_values(self):
        from corecycler.config.settings import TestProfile

        tab = _tab()
        before = tab.get_profile()
        refused = tab.set_profile(TestProfile(max_temperature=40.0, cores_to_test=[1, 9], cycle_count=0))
        assert refused == (
            "Rounds: the profile has 0, the form would show 1",
            "Cores to test: the profile has [1, 9], the form would show [1]",
            "Temperature limit: the profile has 40.0, the form would show 50.0",
        )
        assert tab.get_profile() == before

    @pytest.mark.req("T23.config.load")
    @pytest.mark.parametrize(
        ("name", "label", "value"),
        [
            ("backend", "Program", "gone"),
            ("fft_min", "Smallest FFT", "4"),
            ("threads", "Threads per core", None),
            ("seconds_per_core", "Time per core", 10**12),
            ("stop_on_error", "Stop at the first error", "yes"),
            ("cores_to_test", "Cores to test", 5),
            ("max_temperature", "Temperature limit", "95"),
            ("idle_between_cores", "Pause between cores", float("nan")),
            ("idle_stability_test", "Idle watch after each core", float("inf")),
        ],
    )
    def test_a_value_no_field_takes_is_named_and_the_form_keeps_its_values(self, name, label, value):
        from corecycler.config.settings import TestProfile
        from corecycler.gui.config_tab import CUSTOM_NAME

        tab = _tab()
        assert tab.set_profile(TestProfile(max_temperature=80.0)) == ()
        before = tab.get_profile()
        given = {"seconds_per_core": 90, "cycle_count": 3, "max_temperature": 70.0, name: value}
        assert tab.set_profile(TestProfile(**given)) == (f"{label}: the form cannot take {value!r}",)
        assert tab.get_profile() == before
        assert tab._preset.currentText() != CUSTOM_NAME
        tab._time_spin.setValue(61)
        assert tab._preset.currentText() == CUSTOM_NAME

    @pytest.mark.req("T23.config.load")
    def test_a_broken_value_is_named_and_not_the_other_program_the_profile_is_for(self):
        from corecycler.config.settings import TestProfile

        tab = _tab()
        assert tab.set_profile(TestProfile(backend="y-cruncher", tests=["BKT"])) == ()
        given = TestProfile(backend="mprime", idle_between_cores=float("nan"))
        assert tab.set_profile(given) == ("Pause between cores: the form cannot take nan",)
        assert (tab.get_profile().backend, tab.get_profile().tests) == ("y-cruncher", ["BKT"])

    @pytest.mark.req("T23.config.load")
    def test_a_value_that_fits_only_without_an_earlier_one_is_the_one_named(self, monkeypatch):
        from corecycler.config.settings import TestProfile

        tab = _tab()
        assert tab.set_profile(TestProfile(backend="y-cruncher", tests=["BKT"])) == ()
        compare = tab._show_and_compare

        def never_both(profile):
            if (profile.cycle_count, profile.max_temperature) == (3, 80.0):
                raise ValueError
            return compare(profile)

        monkeypatch.setattr(tab, "_show_and_compare", never_both)
        given = TestProfile(cycle_count=3, max_temperature=80.0)
        assert tab.set_profile(given) == ("Temperature limit: the form cannot take 80.0",)

    @pytest.mark.req("T23.config.load")
    def test_cores_named_in_any_order_and_every_core_named_one_by_one_are_what_the_form_shows(self):
        from corecycler.config.settings import TestProfile

        tab = _tab()
        every = sorted(tab._core_boxes)
        assert len(every) > 2
        assert tab.set_profile(TestProfile(cores_to_test=[every[1], every[0]])) == ()
        assert tab.get_profile().cores_to_test == every[:2]
        assert tab.set_profile(TestProfile(cores_to_test=every[::-1])) == ()
        assert tab.get_profile().cores_to_test is None

    @pytest.mark.req("T23.config.load")
    def test_a_profile_the_form_shows_exactly_is_applied_with_nothing_refused(self):
        from corecycler.config.settings import TestProfile

        tab = _tab()
        assert tab.set_profile(TestProfile(max_temperature=80.0, cores_to_test=[1, 7], cycle_count=2)) == ()
        shown = tab.get_profile()
        assert (shown.max_temperature, shown.cores_to_test, shown.cycle_count) == (80.0, [1, 7], 2)


class TestThreads:
    @pytest.mark.req("T23.config.threads")
    @pytest.mark.parametrize(("cpus", "top"), [(((0, 8),), 2), (((0,),), 1)])
    def test_threads_per_core_offers_only_what_the_cpu_runs(self, cpus, top):
        from corecycler.gui.config_tab import ConfigTab

        _qapp()
        topo = CPUTopology(model_name="Test", family=26, model=0x44, physical_cores=1, ccds=1)
        topo.cores[0] = PhysicalCore(core_id=0, ccd=0, ccx=None, logical_cpus=cpus[0])
        assert ConfigTab(topo)._threads_spin.maximum() == top

    @pytest.mark.req("T23.config.threads")
    @pytest.mark.parametrize(
        ("cpus", "hint"),
        [((0, 8), "1 tests one thread of each core, 2 both."), ((0,), "This CPU runs one thread per core.")],
    )
    def test_threads_per_core_starts_at_1_third_under_program_with_a_hint_that_fits_the_cpu(self, cpus, hint):
        from PySide6.QtWidgets import QGroupBox, QLabel

        from corecycler.gui.config_tab import ConfigTab

        _qapp()
        topo = CPUTopology(model_name="Test", family=26, model=0x44, physical_cores=1, ccds=1)
        topo.cores[0] = PhysicalCore(core_id=0, ccd=0, ccx=None, logical_cpus=cpus)
        tab = ConfigTab(topo)
        spin = tab._threads_spin
        assert (spin.minimum(), spin.value()) == (1, 1)
        grid = next(g for g in tab.findChildren(QGroupBox) if g.title() == "Test program").layout()
        assert grid.itemAtPosition(2, 0).widget().text() == "Threads per core"
        assert hint in [label.text() for label in tab.findChildren(QLabel)]

    @pytest.mark.req("T23.config.threads")
    def test_a_topology_with_no_cores_offers_one_thread(self):
        from corecycler.gui.config_tab import ConfigTab

        _qapp()
        empty = CPUTopology(model_name="Test", family=26, model=0x44, physical_cores=0, ccds=0)
        assert ConfigTab(empty)._threads_spin.maximum() == 1

    @pytest.mark.req("T23.config.threads")
    def test_without_a_readable_topology_one_thread_is_offered(self):
        from corecycler.gui.config_tab import ConfigTab

        _qapp()
        assert ConfigTab(None)._threads_spin.maximum() == 1


class TestUnreadCores:
    @pytest.mark.req("T23.config.cores")
    @pytest.mark.parametrize(
        ("topology", "said"),
        [
            (None, "The CPU's cores could not be read, so no core can be ticked and no test can start."),
            (_topo(), "Every ticked core is tested; at least one must be ticked."),
        ],
    )
    def test_the_cores_note_says_when_no_core_could_be_read(self, topology, said):
        from PySide6.QtWidgets import QLabel

        from corecycler.gui.config_tab import ConfigTab

        _qapp()
        tab = ConfigTab(topology)
        texts = [label.text() for label in tab.findChildren(QLabel)]
        assert said in texts


class TestRetestFailed:
    def test_cores_that_did_not_pass_enable_the_button_and_it_ticks_only_them(self):
        tab = _tab()
        tab.set_cores_to_retest([3, 1])
        assert tab._retest_btn.isEnabled()
        assert tab._retest_btn.text() == "Retest only the 2 cores that did not pass"
        tab._retest_btn.click()
        assert tab.get_profile().cores_to_test == [1, 3]
        tab.set_cores_to_retest([4])
        assert tab._retest_btn.text() == "Retest only the 1 core that did not pass"

    def test_a_run_whose_every_core_passed_disables_the_button(self):
        tab = _tab()
        tab.set_cores_to_retest([2])
        tab.set_cores_to_retest([])
        assert not tab._retest_btn.isEnabled()
        assert tab._retest_btn.text() == "Retest only the cores that did not pass"


CONFIG_CONTROLS = {
    "_preset": "sets Time per core, Rounds, Changing load, Idle watch and Pause between cores to the preset's values",
    "_backend_combo": "offers only the program's instruction sets and shows FFT size only where the program has one",
    "_stress_mode_combo": "read by Start as the instruction set; names the binary a program picks by it;"
    " shown only for a program that lets it be chosen",
    "_tests_combo": "read by Start as the program's own tests to run; shown only where the program has its own",
    "_threads_spin": "read by Start as the threads per core",
    "_fft_combo": "shows Smallest and Largest FFT only for Your own range",
    "_fft_min_spin": "raises Largest FFT to match when it goes above it",
    "_fft_max_spin": "a Largest FFT below Smallest is set back to Smallest",
    "_time_spin": "the preset follows the values: Your own settings when they match none",
    "_cycles_spin": "the preset follows the values",
    "_idle_between_spin": "the preset follows the values",
    "_idle_stability_spin": "the preset follows the values",
    "_max_temp_spin": "read by Start as the temperature limit",
    "_variable_load": "the preset follows the values",
    "_stop_on_error": "read by Start as stop at the first error",
    "_retest_btn": "ticks only the cores that did not pass in the last run",
}
CORE_BOX = "read by Start as a core to test"


def _value_to(name, value):
    return lambda t: getattr(t, name).setValue(value)


CONNECTED = {
    "_preset": (
        "currentIndexChanged",
        lambda t: t._preset.setCurrentIndex(t._preset.findData("QUICK")),
        lambda t: t._time_spin.value() == 120,
    ),
    "_backend_combo": (
        "currentTextChanged",
        lambda t: _fft_box_through_two_programs(t),
        lambda t: t.fft_hidden == [True, False],
    ),
    "_fft_combo": (
        "currentIndexChanged",
        lambda t: t._fft_combo.setCurrentIndex(t._fft_combo.findData("CUSTOM")),
        lambda t: not t._fft_range_widget.isHidden(),
    ),
    "_fft_min_spin": (
        "valueChanged",
        lambda t: (t._fft_max_spin.setValue(64), t._fft_min_spin.setValue(128)),
        lambda t: t._fft_max_spin.value() == 128,
    ),
    "_fft_max_spin": (
        "valueChanged",
        lambda t: (t._fft_min_spin.setValue(128), t._fft_max_spin.setValue(64)),
        lambda t: t._fft_max_spin.value() == 128,
    ),
    "_time_spin": ("valueChanged", _value_to("_time_spin", 777), lambda t: t._preset.currentData() == "CUSTOM"),
    "_cycles_spin": ("valueChanged", _value_to("_cycles_spin", 7), lambda t: t._preset.currentData() == "CUSTOM"),
    "_idle_between_spin": (
        "valueChanged",
        _value_to("_idle_between_spin", 7),
        lambda t: t._preset.currentData() == "CUSTOM",
    ),
    "_idle_stability_spin": (
        "valueChanged",
        _value_to("_idle_stability_spin", 7),
        lambda t: t._preset.currentData() == "CUSTOM",
    ),
    "_variable_load": (
        "toggled",
        lambda t: t._variable_load.setChecked(True),
        lambda t: t._preset.currentData() == "CUSTOM",
    ),
    "_retest_btn": (
        "clicked",
        lambda t: (t.set_cores_to_retest([2]), t._retest_btn.click()),
        lambda t: [core for core, box in t._core_boxes.items() if box.isChecked()] == [2],
    ),
}


def _fft_box_through_two_programs(tab):
    without_fft = next(name for name in available_backends() if not get_backend(name).get_supported_fft_presets())
    tab.fft_hidden = []
    for name in (without_fft, "mprime"):
        tab._backend_combo.setCurrentText(name)
        tab.fft_hidden.append(tab._fft_box.isHidden())


READ_AT_START = {
    "_stress_mode_combo": (lambda t: t._stress_mode_combo.setCurrentIndex(1), lambda p: p.stress_mode != "SSE"),
    "_tests_combo": (
        lambda t: (t._backend_combo.setCurrentText("y-cruncher"), t._tests_combo.setCurrentIndex(2)),
        lambda p: p.tests == ["BKT"],
    ),
    "_threads_spin": (_value_to("_threads_spin", 2), lambda p: p.threads == 2),
    "_max_temp_spin": (_value_to("_max_temp_spin", 80.0), lambda p: p.max_temperature == 80.0),
    "_stop_on_error": (lambda t: t._stop_on_error.setChecked(True), lambda p: p.stop_on_error is True),
}


@pytest.mark.req("T23.contract.config")
def test_every_control_of_the_configuration_tab_is_listed_with_its_reaction():
    from PySide6.QtWidgets import QAbstractButton, QAbstractSpinBox, QComboBox

    tab = _tab()
    found = {*tab.findChildren(QAbstractSpinBox), *tab.findChildren(QComboBox), *tab.findChildren(QAbstractButton)}
    listed = {getattr(tab, name) for name in CONFIG_CONTROLS} | set(tab._core_boxes.values())
    assert found == listed
    assert set(CONNECTED) | set(READ_AT_START) == set(CONFIG_CONTROLS)


@pytest.mark.req("T23.contract.config")
@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize("name", sorted(CONNECTED))
def test_a_connected_control_reacts_only_through_its_connection(name, connected):
    signal, act, reacted = CONNECTED[name]
    tab = _tab()
    if not connected:
        getattr(getattr(tab, name), signal).disconnect()
    act(tab)
    assert reacted(tab) is connected


@pytest.mark.req("T23.contract.config")
@pytest.mark.parametrize("name", sorted(READ_AT_START))
def test_a_control_read_at_start_reaches_the_profile_start_sends(name):
    act, sent = READ_AT_START[name]
    tab = _tab()
    assert not sent(tab.get_profile())
    act(tab)
    assert sent(tab.get_profile())


@pytest.mark.req("T23.contract.config")
def test_a_core_box_reaches_the_profile_start_sends():
    tab = _tab()
    tab._core_boxes[3].setChecked(False)
    assert tab.get_profile().cores_to_test == [0, 1, 2, 4, 5, 6, 7]


@pytest.mark.req("T23.contract.config")
def test_the_chosen_program_reaches_the_profile_start_sends():
    tab = _tab()
    tab._backend_combo.setCurrentText("stress-ng")
    assert tab.get_profile().backend == "stress-ng"

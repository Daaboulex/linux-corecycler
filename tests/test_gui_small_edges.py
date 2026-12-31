"""Small-GUI edge coverage: style formatters and completeness guard, core grid
layout teardown, config profile application."""

from __future__ import annotations

import ast
import os
import subprocess
import sys as _sys
from pathlib import Path

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.engine.topology import CPUTopology, PhysicalCore


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _topo(cores: int = 4) -> CPUTopology:
    topo = CPUTopology(model_name="Test", family=26, model=0x44, physical_cores=cores, ccds=1)
    for cid in range(cores):
        topo.cores[cid] = PhysicalCore(core_id=cid, ccd=0, ccx=None, logical_cpus=(cid,))
    return topo


class TestStyleFormatters:
    def test_scheduler_phase_label_capitalizes_and_tolerates_empty(self):
        from corecycler.gui.style import scheduler_phase_label

        assert scheduler_phase_label("coarse") == "Coarse"
        assert scheduler_phase_label("") == ""

    def test_duration_str_hours_and_days(self):
        from corecycler.gui.style import duration_str

        assert duration_str(3661) == "1h 01m"
        assert duration_str(90061) == "1d 01h"

    def test_span_str_missing_bound_is_absent(self):
        from corecycler.gui.style import ABSENT, span_str

        assert span_str(None, "2026-07-24T00:00:00") == ABSENT
        assert span_str("2026-07-24T00:00:00", None) == ABSENT

    def test_span_str_malformed_iso_is_absent(self):
        from corecycler.gui.style import ABSENT, span_str

        assert span_str("not-a-date", "also-not-a-date") == ABSENT

    def test_span_str_valid_range(self):
        from corecycler.gui.style import span_str

        assert span_str("2026-07-24T00:00:00", "2026-07-24T01:30:00") == "1h 30m"


def written_kinds(package: Path) -> tuple[set[str], list[str]]:
    position = {"Announce": 0, "event": 1, "insert_tuner_event": 3}
    kinds, unnamed = set(), []
    for path in sorted(package.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            name = isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name not in position:
                continue
            given = [k.value for k in node.keywords if k.arg in ("kind", "severity")] + node.args[position[name] :]
            if given and isinstance(given[0], ast.Constant):
                kinds.add(given[0].value)
            elif not (given and isinstance(given[0], ast.Name)):
                unnamed.append(f"{path.name}:{node.lineno}")
    return kinds, unnamed


class TestTunerWords:
    @pytest.mark.req("UI5.words")
    def test_an_event_is_named_by_its_kind_s_label_and_an_unknown_kind_as_stored(self):
        from corecycler.gui.style import event_text

        assert event_text("co_left", "core 2 reads -9") == "CO not written back: core 2 reads -9"
        assert event_text("taken_back", "core 2: written again") == "Taken back: core 2: written again"
        assert event_text("paused", "thermal: the CPU did not cool") == "Paused: Too hot: the CPU did not cool"
        assert event_text("info", "thermal: as stored") == "info: thermal: as stored"

    @pytest.mark.req("UI5.words")
    def test_every_kind_of_event_the_tuner_writes_has_a_label_in_words_and_no_label_is_left_over(self):
        import corecycler.tuner
        from corecycler.gui.style import EVENT_LABELS

        kinds, unnamed = written_kinds(Path(corecycler.tuner.__file__).parent)
        assert unnamed == []
        assert kinds == set(EVENT_LABELS)
        assert [
            label for label in EVENT_LABELS.values() if not label[0].isupper() or "_" in label or "--" in label
        ] == []

    def test_the_kinds_are_read_from_every_way_an_event_is_written_and_a_kind_that_is_no_name_is_told(self, tmp_path):
        (tmp_path / "one.py").write_text(
            'Announce("first", "text")\nAnnounce(kind="second", text="text")\n'
            'store.event(1, "third", "text", boot)\ndb.insert_tuner_event(1, "text", boot, "fourth")\n'
            'db.insert_tuner_event(1, "text", severity="fifth")\nstore.event(1, kind, "text", boot)\n'
            'record.event()\nother("sixth")\n'
        )
        (tmp_path / "two.py").write_text('\nstore.event(1, made(), "text", boot)\ndb.insert_tuner_event(1, "text")\n')
        assert written_kinds(tmp_path) == (
            {"first", "second", "third", "fourth", "fifth"},
            ["one.py:7", "two.py:2", "two.py:3"],
        )

    def test_a_pause_is_said_by_its_reason_s_label(self):
        from corecycler.gui.style import pause_text

        assert pause_text("thermal: the CPU did not cool") == "Too hot: the CPU did not cool"
        assert pause_text("not_a_reason: as stored") == "not_a_reason: as stored"
        assert pause_text("thermal") == "thermal"

    @pytest.mark.req("T22.F11")
    def test_an_incidents_pause_is_labelled_without_naming_one_kind_for_all(self):
        from corecycler.gui.style import pause_text

        detail = "1 crash nobody could be blamed for, 1 soak failure"
        assert pause_text(f"incidents: {detail}") == f"Incidents: {detail}"

    @pytest.mark.req("UI1.range")
    def test_the_power_state_reads_as_words(self):
        from corecycler.gui.style import power_text

        pairs = (
            ("power profile", "balanced"),
            ("platform profile", "power-saver"),
            ("governor", "powersave"),
            ("EPP", "power"),
            ("boost", "1"),
            ("scaling maximum MHz", "4300"),
            ("new knob", "x"),
        )
        assert power_text(pairs) == (
            "profile balanced, platform profile power-saver, governor powersave, EPP power, boost on, max MHz 4300,"
            " new knob x"
        )
        assert power_text((("boost", "0"),)) == "boost off"

    @pytest.mark.req("UI1.stage")
    def test_a_stage_is_said_in_words(self):
        from corecycler.gui.style import stage_label

        assert (stage_label("transient"), stage_label("later")) == ("Changing loads", "later")


class TestStyleCompletenessGuard:
    """_assert_complete is the import-time guard that a new phase/state/status
    cannot ship unstyled. Each arm must actually fire when its map is broken."""

    @pytest.mark.parametrize(
        ("table", "kind"), [("TUNER_PHASE_LABELS", "Phase"), ("PAUSE_LABELS", "PauseReason"), ("STAGE_LABELS", "Stage")]
    )
    @pytest.mark.req("UI1.pause")
    def test_a_member_without_a_label_raises(self, monkeypatch, table, kind):
        from corecycler.gui import style

        trimmed = dict(getattr(style, table))
        dropped = next(iter(trimmed))
        trimmed.pop(dropped)
        monkeypatch.setattr(style, table, trimmed)
        with pytest.raises(AssertionError, match=f"{kind} has no label for .*{dropped.name}"):
            style._assert_complete()

    @pytest.mark.req("UI1.pause")
    def test_the_label_of_a_failure_at_a_value_the_session_does_not_own_puts_no_core_outside_the_session(self):
        from corecycler.gui.style import PAUSE_LABELS
        from corecycler.tuner.machine.types import PauseReason

        assert "outside the session" not in PAUSE_LABELS[PauseReason.HELD_KNOB]

    def test_state_color_label_mismatch_raises(self, monkeypatch):
        from corecycler.gui import style

        extra = dict(style.GRID_STATE_LABELS)
        extra["brand-new-state"] = "Brand new"
        monkeypatch.setattr(style, "GRID_STATE_LABELS", extra)
        with pytest.raises(AssertionError, match="disagree on states"):
            style._assert_complete()

    def test_unstyled_session_status_raises(self, monkeypatch):
        from corecycler.gui import style

        extra = dict(style.SESSION_STATUS_LABELS)
        extra["brand-new-status"] = "Brand new"
        monkeypatch.setattr(style, "SESSION_STATUS_LABELS", extra)
        with pytest.raises(AssertionError, match="missing statuses"):
            style._assert_complete()


class TestCoreGridEdges:
    def test_cell_shows_scheduler_phase_while_testing(self):
        _qapp()
        from corecycler.gui.widgets.core_grid import CoreCell

        cell = CoreCell(core_id=0, ccd=0, has_vcache=False)
        cell._state = "testing"
        cell._scheduler_phase = "coarse"
        cell._refresh_labels()
        assert "Coarse" in cell._status_label.text()

    def test_cell_shows_the_label_of_each_machine_phase_and_an_unknown_phase_as_given(self):
        _qapp()
        from corecycler.gui.style import TUNER_PHASE_LABELS
        from corecycler.gui.widgets.core_grid import CoreCell
        from corecycler.tuner.machine.types import Phase

        cell = CoreCell(core_id=0, ccd=0, has_vcache=False)
        shown = {}
        for value in [*(phase.value for phase in Phase), "confirm"]:
            cell.update_telemetry(tuner_phase=value)
            shown[value] = cell._status_label.text()
        assert shown == {phase.value: TUNER_PHASE_LABELS[phase] for phase in Phase} | {"confirm": "confirm"}
        assert all(shown[phase.value] != phase.value for phase in Phase)

    def test_set_topology_clears_nested_layouts(self):
        _qapp()
        from PySide6.QtWidgets import QLabel, QVBoxLayout

        from corecycler.gui.widgets.core_grid import CoreGridWidget

        grid = CoreGridWidget(_topo())
        inner = QVBoxLayout()
        inner.addWidget(QLabel("deep"))
        nested = QVBoxLayout()
        nested.addWidget(QLabel("nested"))
        nested.addLayout(inner)
        grid._layout.addLayout(nested)

        grid.set_topology(_topo(2))

        assert set(grid._cells) == {0, 1}


class TestConfigTabProfile:
    def test_set_profile_applies_fft_bounds_and_clears_cores(self):
        _qapp()
        from corecycler.gui.config_tab import ConfigTab

        tab = ConfigTab()
        profile = tab.get_profile()
        profile.fft_preset = "CUSTOM"
        profile.fft_min = 16
        profile.fft_max = 4096
        assert tab.set_profile(profile) == ()

        assert tab._fft_min_spin.value() == 16
        assert tab._fft_max_spin.value() == 4096


@pytest.mark.req("T23.style")
@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        (subprocess.CompletedProcess([], 0, "breeze\n", ""), None),
        (subprocess.CompletedProcess([], -11, "", ""), "system Qt style crashed in a probe (SIGSEGV)"),
        (subprocess.CompletedProcess([], -250, "", ""), "system Qt style crashed in a probe (signal 250)"),
        (
            subprocess.CompletedProcess([], 1, "", "start\nqt.qpa.plugin: could not load\n\n"),
            "system Qt style probe exited 1: qt.qpa.plugin: could not load",
        ),
        (subprocess.CompletedProcess([], 3, "", ""), "system Qt style probe exited 3: no output"),
        (subprocess.TimeoutExpired("probe", 15), "system Qt style probe did not finish in 15 s"),
        (OSError("no interpreter"), "system Qt style probe could not run: no interpreter"),
    ],
)
def test_the_style_probe_names_why_the_system_style_cannot_run(monkeypatch, outcome, said):
    from corecycler.gui import style

    monkeypatch.delenv("QT_STYLE_OVERRIDE", raising=False)
    asked = []

    def run(command, **kwargs):
        asked.append((command, kwargs))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    assert style.style_problem(run) == said
    ((command, kwargs),) = asked
    assert command[:2] == [_sys.executable, "-c"]
    assert kwargs["env"]["PYTHONPATH"].split(os.pathsep) == [path for path in _sys.path if path]


@pytest.mark.req("T23.style")
def test_a_style_the_owner_chose_is_not_probed(monkeypatch):
    from corecycler.gui import style

    monkeypatch.setenv("QT_STYLE_OVERRIDE", "Fusion")
    assert style.style_problem(lambda *a, **k: pytest.fail("probed a style the owner chose")) is None


@pytest.mark.req("T23.style")
def test_the_real_probe_starts_qt_and_finds_no_problem_offscreen(monkeypatch):
    from corecycler.gui import style

    monkeypatch.delenv("QT_STYLE_OVERRIDE", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    assert style.style_problem() is None


@pytest.mark.req("T23.style")
def test_a_real_probe_that_fails_names_its_last_error_line(monkeypatch):
    from corecycler.gui import style

    monkeypatch.delenv("QT_STYLE_OVERRIDE", raising=False)
    monkeypatch.setattr(style, "STYLE_PROBE", "import sys\nsys.stderr.write('first\\nprobe said no\\n')\nsys.exit(2)\n")
    assert style.style_problem() == "system Qt style probe exited 2: probe said no"


@pytest.mark.req("T23.style")
@pytest.mark.parametrize("code", [0, -11])
def test_the_fallback_sets_fusion_only_when_the_probe_fails(monkeypatch, caplog, code):
    from corecycler.gui import style

    monkeypatch.setenv("QT_STYLE_OVERRIDE", "recorded so teardown removes it")
    monkeypatch.delenv("QT_STYLE_OVERRIDE")
    problem = style.fall_back_to_fusion(lambda *a, **k: subprocess.CompletedProcess([], code, "", ""))
    if code == 0:
        assert problem is None and "QT_STYLE_OVERRIDE" not in os.environ and caplog.text == ""
    else:
        assert problem == "system Qt style crashed in a probe (SIGSEGV)"
        assert os.environ["QT_STYLE_OVERRIDE"] == "Fusion"
        assert f"{problem}: running in Fusion" in caplog.text


def test_a_real_modal_dialog_in_a_test_fails_at_once_instead_of_hanging():
    from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

    QApplication.instance() or QApplication([])
    for opened in (
        lambda: QMessageBox.information(None, "t", "t"),
        lambda: QMessageBox.warning(None, "t", "t"),
        lambda: QMessageBox.question(None, "t", "t"),
        lambda: QMessageBox.critical(None, "t", "t"),
        lambda: QMessageBox().exec(),
        lambda: QDialog().exec(),
    ):
        with pytest.raises(AssertionError, match="real modal dialog"):
            opened()

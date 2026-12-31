from __future__ import annotations

import json
import sys
from dataclasses import replace

import pytest

if not hasattr(sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("History tab tests require real PySide6", allow_module_level=True)

from PySide6.QtGui import QTextDocument
from PySide6.QtWidgets import QApplication, QMessageBox

from corecycler.gui.history_tab import HistoryTab, coverage_text
from corecycler.gui.style import theme, tuner_phase_label
from corecycler.history.db import HistoryDB
from corecycler.smu.driver import SHAPER_BAND_NAMES
from corecycler.smu.writer_lock import co_writer
from corecycler.tuner.live import Identity, Store
from corecycler.tuner.machine.types import Phase
from tests._machine import this_boot
from tests._old_rows import seed_old_session
from tests._tuner_world import UNREADABLE_ROWS, save_machine_session

NO_EVIDENCE = json.dumps({"records": [], "unblamed_corrected": False})


@pytest.fixture(autouse=True, scope="module")
def _qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def dialogs(monkeypatch):
    from unittest.mock import MagicMock

    import corecycler.gui.history_tab as ht

    box = MagicMock()
    box.StandardButton = QMessageBox.StandardButton
    box.question.return_value = QMessageBox.StandardButton.No
    monkeypatch.setattr(ht, "QMessageBox", box)
    return box


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


def tuner_view(db) -> HistoryTab:
    tab = HistoryTab(db)
    tab._view_mode = tab.VIEW_TUNER
    tab.refresh()
    return tab


def under(tab: HistoryTab, row: int, head: str):
    table = tab._runs_table
    heads = [table.horizontalHeaderItem(column).text() for column in range(table.columnCount())]
    return table.item(row, heads.index(head))


def cell(tab: HistoryTab, row: int, head: str) -> str:
    return under(tab, row, head).text()


def plain(label) -> str:
    document = QTextDocument()
    document.setHtml(label.text())
    return document.toPlainText()


def test_sessions_list_newest_first_and_leave_out_old_engine_rows(db, tmp_path):
    first = save_machine_session(db, tmp_path, "completed", session_id=1)
    old = seed_old_session(db)
    saved = save_machine_session(db, tmp_path, "paused", session_id=old + 1)
    tab = tuner_view(db)
    assert [sess.id for sess in tab._tuner_sessions] == [saved.session_id, first.session_id]
    assert (cell(tab, 0, "Status"), cell(tab, 0, "Cores"), cell(tab, 0, "Proven")) == ("Paused", "2", "0/2")
    assert tab._total_label.text() == "Tuning sessions: 2"
    assert tab._view_select.currentText() == "Tuning sessions (2)"


def test_a_proven_session_counts_its_proven_cores(db, tmp_path):
    saved = save_machine_session(db, tmp_path, "completed")
    proven = replace(saved, cores=tuple(replace(record, phase=Phase.PROVEN) for record in saved.cores))
    Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None)).save(proven, this_boot())
    tab = tuner_view(db)
    assert cell(tab, 0, "Proven") == "2/2"


@pytest.mark.req("E6.C", "UI4")
def test_the_detail_shows_cores_tests_events_and_boots(db, tmp_path):
    saved = save_machine_session(db, tmp_path, "paused")
    core = saved.cores[0].core
    row = db.insert_tuner_test(
        saved.session_id, this_boot(), 1, "search", "1t", "1t", core, -3, "[]", "[0]", 60.0, "{}"
    )
    db.end_tuner_test(
        row,
        "silicon",
        12.0,
        "[]",
        None,
        NO_EVIDENCE,
        "y-cruncher error",
        "{}",
        "",
        peaks_json=f'{{"{core}": 4421.0}}',
    )
    db.insert_tuner_event(saved.session_id, "user: paused by the owner", this_boot(), "paused")
    db.insert_tuner_boot(this_boot(), "2402", None, None, None, "[]", "{}")
    tab = tuner_view(db)
    assert tab._core_results_table.rowCount() == len(saved.cores)
    first = [tab._core_results_table.item(0, column).text() for column in range(7)]
    phase = tuner_phase_label(saved.cores[0].phase)
    assert first == [str(core), phase, str(saved.cores[0].value), "-", "1", "Failed", "4421"]
    assert tab._core_results_table.item(1, 6).text() == "-"
    text = tab._events_log.toPlainText()
    assert f"core {core}, Search, one thread, at -3: Failed  y-cruncher error" in text
    cfg = saved.config
    assert f"  Deepest offset to try: {cfg.max_offset} counts" in text
    assert "  Search time limit per core: 7200 s (2 h)" in text
    assert "  Endurance: off" in text and "  Burst segment: 480 s (8 min)" in text
    assert "  Fine step: 1 count\n" in text and "  Pause after first-value failures: 0 cores" in text
    assert "Paused: Asked by you: paused by the owner" in text
    assert f"  {this_boot()}  first seen " in text and "BIOS 2402" in text
    assert f", deepest offset {cfg.max_offset}, {cfg.k_1t} and {cfg.k_2t} passes to prove" in tab._detail_info.text()
    assert tab._detail_info.text().endswith("power at start: platform profile balanced")
    assert f"  core {core}: 4421 MHz with the scaling maximum at unknown, boost unknown" in text
    assert not tab._load_co_btn.isEnabled()


@pytest.mark.req("T22.F9")
def test_an_all_core_test_is_listed_and_counted_with_its_cpus_and_values_never_as_one_core(db, tmp_path):
    saved = save_machine_session(db, tmp_path, "paused")
    first, second = (record.core for record in saved.cores)
    own = db.insert_tuner_test(
        saved.session_id, this_boot(), 1, "search", "1t", "1t", first, -3, "[]", "[0]", 60.0, "{}"
    )
    covered = {str(core): {"cells": [[4300, 60, 30.0]], "unreadable_s": 0.0} for core in (first, second)}
    db.end_tuner_test(own, "pass", 60.0, "[]", None, NO_EVIDENCE, "", "{}", "", coverage_json=json.dumps(covered))
    vector = json.dumps([[first, -5], [second, -7]])
    hot = db.insert_tuner_test(
        saved.session_id, this_boot(), 2, "steady", "hot", "1t", first, -5, vector, "[0, 1, 2, 3]", 300.0, "{}"
    )
    db.end_tuner_test(hot, "silicon", 300.0, "[]", None, NO_EVIDENCE, "", "{}", "", coverage_json=json.dumps(covered))
    tab = tuner_view(db)
    text = tab._events_log.toPlainText()
    assert f"core {first}, Search, one thread, at -3: Passed{coverage_text(json.dumps(covered), first)}\n" in text
    assert f"  Hot all-core, cpus 0-3, cores {first} at -5, {second} at -7: Failed\n" in text
    assert "-- Tests: 1 single-core, 1 all-core or group --" in text
    tests_and_last = [tab._core_results_table.item(0, column).text() for column in (0, 4, 5)]
    assert tests_and_last == [str(first), "1", "Passed"]
    assert [tab._core_results_table.item(1, column).text() for column in (4, 5)] == ["0", "-"]


@pytest.mark.req("UI4.evidence")
@pytest.mark.parametrize(
    ("evidence", "says"),
    [
        (NO_EVIDENCE, "Passed\n"),
        (json.dumps({"records": [{"core": 1}], "unblamed_corrected": False}), "Passed, machine check on core 1\n"),
        (
            json.dumps({"records": [{"core": 5}, {"core": 1}, {"core": 5}], "unblamed_corrected": False}),
            "Passed, machine check on core 1, 5\n",
        ),
        ("[]", "Passed, evidence not readable\n"),
    ],
    ids=["none", "one core", "two cores", "unreadable"],
)
def test_a_listed_test_names_the_cores_a_machine_check_was_logged_on(db, tmp_path, evidence, says):
    saved = save_machine_session(db, tmp_path, "paused")
    row = db.insert_tuner_test(saved.session_id, this_boot(), 1, "soak", "soak", "1t", 0, 0, "[]", "[]", 300.0, "{}")
    db.end_tuner_test(row, "pass", 300.0, "[]", None, evidence, "", "{}", "")
    lines = tuner_view(db)._events_log.toPlainText().split("-- Tests: ")[1].splitlines(keepends=True)
    assert lines[1].partition(": ")[2] == says


def _ended_test(db, saved, token, stage, core, cpus, power, peaks):
    vector = json.dumps([[record.core, -3] for record in saved.cores])
    row = db.insert_tuner_test(
        saved.session_id, this_boot(), token, stage, "1t", "1t", core, -3, vector, json.dumps(cpus), 60.0, power
    )
    db.end_tuner_test(row, "pass", 60.0, "[]", None, NO_EVIDENCE, "", "{}", "", peaks_json=json.dumps(peaks))


@pytest.mark.req("T22.F10")
def test_a_core_s_peak_counts_only_its_own_tests_against_the_ceiling_of_the_cpus_it_ran_on(db, tmp_path):
    saved = save_machine_session(db, tmp_path, "paused")
    first, second = (record.core for record in saved.cores)
    split = [["scaling maximum MHz", "2064 on cpus 0; 3228 on cpus 1"]]
    power = json.dumps({"max_mhz": None, "boost": "1", "split": split, "ceilings": [[0, 2064.0], [1, 3228.0]]})
    _ended_test(db, saved, 1, "search", first, [0], power, {first: 2050.0, second: 3200.0})
    _ended_test(db, saved, 2, "steady", first, [0, 1], power, {first: 2060.0, second: 3220.0})
    tab = tuner_view(db)
    assert [tab._core_results_table.item(row, 6).text() for row in (0, 1)] == ["2050", "-"]
    ranges = tab._events_log.toPlainText().split("-- Highest clock per core and range, every session --\n")[1]
    assert ranges == f"  core {first}: 2050 MHz with the scaling maximum at 2064 MHz, boost 1"


@pytest.mark.req("T22.F10")
@pytest.mark.parametrize(
    ("power", "cpus", "ceiling"),
    [
        ({"boost": "1", "ceilings": [[0, 4300.0], [1, 4500.0]]}, [0, 1], "4500 MHz"),
        ({"boost": "1", "ceilings": [[0, 4300.0], [1, None]]}, [0, 1], "unknown"),
        ({"boost": "1", "ceilings": [[0, 4300.0]]}, [1], "unknown"),
        ({"max_mhz": 4300.0, "boost": "1", "split": []}, [1], "4300 MHz"),
        ({"max_mhz": 4300.0, "boost": "1"}, [1], "unknown"),
        (
            {"max_mhz": None, "boost": "1", "split": [["scaling maximum MHz", "4300 on cpus 0; 5100 on cpus 1"]]},
            [1],
            "unknown",
        ),
    ],
)
def test_a_peak_names_a_ceiling_only_where_every_cpu_the_test_ran_on_was_read(db, tmp_path, power, cpus, ceiling):
    saved = save_machine_session(db, tmp_path, "paused")
    core = saved.cores[0].core
    _ended_test(db, saved, 1, "live1", core, cpus, json.dumps(power), {core: 4290.0})
    text = tuner_view(db)._events_log.toPlainText()
    assert f"  core {core}: 4290 MHz with the scaling maximum at {ceiling}, boost 1" in text


@pytest.mark.req("UI4.setup.names")
def test_the_setup_is_shown_under_the_names_a_changed_setup_is_told_in(db, tmp_path):
    saved = save_machine_session(db, tmp_path, "paused")
    recorded = replace(saved, setup=(("app", "1.2.3"), ("memory_clocks", "fclk 2033"), ("topology", "online 0-3")))
    Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None)).save(recorded, this_boot())
    text = tuner_view(db)._events_log.toPlainText()
    assert "-- Setup --\n  tuner version: 1.2.3\n  memory clocks: fclk 2033\n  core layout: online 0-3\n" in text


@pytest.mark.req("S0.view")
def test_the_detail_shows_the_setup_the_session_recorded_its_curve_shaper_included(db, tmp_path):
    saved = save_machine_session(db, tmp_path, "paused")
    shaper = "Min 0/0/0, Low 0/0/0, Medium 0/0/0, High 0/0/0, Max 0/0/0"
    recorded = replace(saved, setup=(("bios", "A"), ("curve_shaper", shaper), ("future_key", "kept")))
    Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None)).save(recorded, this_boot())
    tab = tuner_view(db)
    text = tab._events_log.toPlainText()
    assert f"-- Setup --\n  BIOS: A\n  Curve Shaper: {shaper}\n  future_key: kept\n" in text


def with_values(db, tmp_path, status: str):
    saved = save_machine_session(db, tmp_path, status)
    proven = tuple(replace(record, value=value) for record, value in zip(saved.cores, (-3, -1), strict=True))
    saved = replace(saved, cores=proven, config=replace(saved.config, safety_margin=2))
    Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None)).save(saved, this_boot())
    return saved


@pytest.mark.req("MARGIN.shown")
@pytest.mark.parametrize(("status", "final"), [("completed", ["-1", "0"]), ("paused", ["-", "-"])])
def test_the_detail_shows_the_final_value_beside_the_tested_one_once_the_session_is_completed(
    db, tmp_path, status, final
):
    with_values(db, tmp_path, status)
    table = tuner_view(db)._core_results_table
    assert [table.horizontalHeaderItem(column).text() for column in (2, 7)] == ["Value", "Final value"]
    assert [table.item(row, 2).text() for row in (0, 1)] == ["-3", "-1"]
    assert [table.item(row, 7).text() for row in (0, 1)] == final


@pytest.mark.req("MARGIN.shown")
def test_a_completed_session_loads_its_final_values_into_the_curve_tuner(db, tmp_path):
    with_values(db, tmp_path, "completed")
    tab = tuner_view(db)
    assert tab._load_co_btn.isEnabled()
    loaded = []
    tab.load_profile_requested.connect(loaded.append)
    tab._on_load_co_profile()
    assert loaded == [{0: -1, 1: 0}]


@pytest.mark.req("S1.load.shaper")
def test_a_session_proven_with_a_curve_shaper_loads_its_table_after_its_values(db, tmp_path):
    saved = save_machine_session(db, tmp_path, "completed")
    bands = ((0, 0, 0), (-30, -27, -12), (0, 0, 0), (0, 0, 0), (0, 0, 0))
    recorded = "Min 0/0/0, Low 0/0/0, Medium 0/0/0, High 0/0/0, Max -5/-5/-5"
    proven = replace(
        saved, shaper=tuple(zip(SHAPER_BAND_NAMES, bands, strict=True)), setup=(("curve_shaper", recorded),)
    )
    Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None)).save(proven, this_boot())
    tab = tuner_view(db)
    sent = []
    tab.load_profile_requested.connect(lambda values: sent.append(("values", values)))
    tab.load_shaper_requested.connect(lambda table: sent.append(("table", table)))
    tab._on_load_co_profile()
    assert sent == [("values", {record.core: record.value for record in saved.cores}), ("table", bands)]


@pytest.mark.req("S1.load.shaper")
@pytest.mark.parametrize(
    ("recorded", "sent"),
    [
        ("Min 0/0/0, Low 0/0/0, Medium 0/0/0, High 0/0/0, Max 0/0/0", [((0, 0, 0),) * 5]),
        (
            "Min 0/0/0, Low -30/-27/-12, Medium 0/0/0, High 0/0/0, Max 0/0/0",
            [((0, 0, 0), (-30, -27, -12), (0, 0, 0), (0, 0, 0), (0, 0, 0))],
        ),
        ("none on this generation", []),
        ("unreadable: the SMU refused the read or its band check failed", []),
        (None, []),
    ],
    ids=["at 0", "set in the BIOS", "a CPU without one", "unread", "not recorded"],
)
def test_a_session_of_the_co_alone_loads_the_curve_shaper_its_setup_recorded_after_its_values(
    db, tmp_path, recorded, sent
):
    saved = save_machine_session(db, tmp_path, "completed")
    setup = () if recorded is None else (("curve_shaper", recorded),)
    Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None)).save(replace(saved, setup=setup), this_boot())
    tab = tuner_view(db)
    tables = []
    tab.load_shaper_requested.connect(tables.append)
    tab._on_load_co_profile()
    assert tables == sent


@pytest.mark.req("UNREAD.load_co")
def test_a_session_that_turns_unreadable_after_it_is_shown_loads_nothing_and_says_why(db, tmp_path):
    saved = save_machine_session(db, tmp_path, "completed")
    tab = tuner_view(db)
    db._execute_raw(
        "UPDATE tuner_sessions SET machine_json = json_remove(machine_json, '$.base_co') WHERE id = ?",
        (saved.session_id,),
    )
    changes = db._execute_raw("SELECT total_changes()").fetchone()[0]
    loaded = []
    tab.load_profile_requested.connect(loaded.append)
    tab._on_load_co_profile()
    assert tab._detail_info.text() == f"session {saved.session_id} could not be read: KeyError('base_co')"
    assert theme.COLOR_FAIL in tab._detail_info.styleSheet()
    assert not tab._load_co_btn.isEnabled()
    assert (loaded, db._execute_raw("SELECT total_changes()").fetchone()[0]) == ([], changes)


def test_a_continued_session_names_its_parent(db, tmp_path):
    parent = save_machine_session(db, tmp_path, "superseded", session_id=1)
    child = save_machine_session(db, tmp_path, "paused", session_id=2)
    db.link_session(child.session_id, parent.session_id, "continue")
    tab = tuner_view(db)
    assert "continued from session 1" in tab._detail_info.text()


@pytest.mark.req("A2.both.result")
def test_a_both_session_names_the_parent_whose_split_it_proves_and_its_curve_shaper(db, tmp_path):
    parent = save_machine_session(db, tmp_path, "completed", session_id=1)
    child = save_machine_session(db, tmp_path, "completed", session_id=2)
    table = tuple((name, (0, -2 if name == "Max" else 0, 0)) for name in ("Min", "Low", "Medium", "High", "Max"))
    Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None)).save(replace(child, shaper=table), this_boot())
    db.link_session(child.session_id, parent.session_id, "both")
    info = tuner_view(db)._detail_info.text().split("  |  ")
    assert "Both mode on the split of session 1" in info
    assert "Curve Shaper Min 0/0/0, Low 0/0/0, Medium 0/0/0, High 0/0/0, Max 0/-2/0" in info


@pytest.mark.req("A2.both.result")
def test_a_co_session_names_no_curve_shaper(db, tmp_path):
    save_machine_session(db, tmp_path, "completed")
    info = tuner_view(db)._detail_info.text().split("  |  ")
    assert [item for item in info if item.startswith("Curve Shaper")] == []


@pytest.mark.req("UNREAD.shown")
@pytest.mark.parametrize(("machine_json", "error"), UNREADABLE_ROWS)
def test_an_unreadable_session_is_named_in_the_list_and_the_detail(db, tmp_path, machine_json, error):
    saved = save_machine_session(db, tmp_path, "paused")
    db._execute_raw(f"UPDATE tuner_sessions SET machine_json = {machine_json} WHERE id = ?", (saved.session_id,))
    tab = tuner_view(db)
    named = f"session {saved.session_id} could not be read: {error}"
    proven = under(tab, 0, "Proven")
    assert (proven.text(), proven.toolTip(), cell(tab, 0, "Cores")) == ("unreadable", named, "?")
    assert (tab._detail_info.text(), tab._events_log.toPlainText()) == (named, named)
    assert theme.COLOR_FAIL in tab._detail_info.styleSheet()
    assert tab._core_results_table.rowCount() == 0
    assert not tab._load_co_btn.isEnabled()


class TestDelete:
    def test_a_session_a_driver_runs_is_kept(self, db, tmp_path, dialogs):
        save_machine_session(db, tmp_path, "running")
        tab = tuner_view(db)
        with co_writer(record=True):
            tab._delete_tuner_sessions([0])
        assert "mid-run" in dialogs.warning.call_args.args[2]
        assert len(db.list_machine_sessions()) == 1

    def test_an_interrupted_session_without_a_driver_can_go(self, db, tmp_path, dialogs):
        save_machine_session(db, tmp_path, "running")
        tab = tuner_view(db)
        dialogs.question.return_value = QMessageBox.StandardButton.Yes
        tab._delete_tuner_sessions([0])
        assert db.list_machine_sessions() == []

    def test_a_parent_goes_only_with_or_after_its_successor(self, db, tmp_path, dialogs):
        save_machine_session(db, tmp_path, "superseded", session_id=1)
        save_machine_session(db, tmp_path, "paused", session_id=2)
        db.link_session(2, 1, "restart")
        tab = tuner_view(db)
        dialogs.question.return_value = QMessageBox.StandardButton.Yes
        tab._delete_tuner_sessions([1])
        assert "Session 1 carries on as session 2" in dialogs.warning.call_args.args[2]
        assert [sess.id for sess in db.list_machine_sessions()] == [2, 1]
        tab._delete_tuner_sessions([0, 1])
        assert db.list_machine_sessions() == []


@pytest.mark.req("T22.F8", "T22.F25")
@pytest.mark.parametrize("driver", [True, False])
def test_the_session_list_says_interrupted_once_the_driver_is_gone(db, tmp_path, driver):
    save_machine_session(db, tmp_path, "running")
    save_machine_session(db, tmp_path, "completed", session_id=2)
    with co_writer(record=driver):
        tab = tuner_view(db)
    shown = "Running" if driver else "Interrupted"
    assert cell(tab, 1, "Status") == shown
    assert plain(tab._counts_label).split() == ["Completed:", "1", f"{shown}:", "1"]


@pytest.mark.req("T22.F7")
@pytest.mark.parametrize(
    ("boot", "driver", "said"),
    [
        ("0" * 32, False, "no verdict: its boot ended"),
        (None, False, "no verdict: the driver stopped"),
        (None, True, "running"),
    ],
)
def test_an_open_test_says_how_it_ended(db, tmp_path, boot, driver, said):
    saved = save_machine_session(db, tmp_path, "running")
    core = saved.cores[0].core
    db.insert_tuner_test(
        saved.session_id, boot or this_boot(), 1, "search", "1t", "1t", core, -3, "[]", "[0]", 60.0, "{}"
    )
    with co_writer(record=driver):
        tab = tuner_view(db)
    lines = tab._events_log.toPlainText().splitlines()
    assert any(line.endswith(f"core {core}, Search, one thread, at -3: {said}") for line in lines)


@pytest.mark.req("A2.coverage")
@pytest.mark.parametrize(
    ("record", "said"),
    [
        (None, ""),
        ('{"0": {"cells": [], "unreadable_s": 0.0}}', ""),
        ('{"1": {"cells": [[5000, 60, 1.0]], "unreadable_s": 0.0}}', ""),
        (
            '{"0": {"cells": [[4800, 55, 9.5], [5600, 75, 10.1]], "unreadable_s": 0.4}}',
            "  covered 4800-5700 MHz at 55-80 C for 19.6 s, 0.4 s unreadable",
        ),
        ('{"0": {"cells": [], "unreadable_s": 2.0}}', "  2.0 s unreadable"),
    ],
)
def test_a_test_line_says_the_tested_core_s_coverage_as_read(record, said):
    from corecycler.gui.history_tab import coverage_text

    assert coverage_text(record, 0) == said


@pytest.mark.req("UI5.words")
def test_the_detail_words_a_pause_as_the_tuner_tab_does_and_shows_any_other_line_as_written(db, tmp_path):
    saved = save_machine_session(db, tmp_path, "paused")
    db.insert_tuner_event(saved.session_id, "outside_write: core 0 -3 to -5", this_boot(), "paused")
    db.insert_tuner_event(saved.session_id, "outside_write: core 1 -2 to 0", this_boot(), "info")
    db.insert_tuner_event(saved.session_id, "core 2 reads -9", this_boot(), "co_left")
    text = tuner_view(db)._events_log.toPlainText()
    assert "  Paused: Something else changed the CO: core 0 -3 to -5" in text
    assert "  info: outside_write: core 1 -2 to 0" in text
    assert "  CO not written back: core 2 reads -9" in text
    assert "aused: outside_write" not in text

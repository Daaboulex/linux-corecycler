"""Headless CLI: argument handling, forwarding to the tuner driver, status and doctor."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from functools import partial
from itertools import chain
from pathlib import Path

import pytest

from corecycler import cli
from corecycler.history.db import HistoryDB
from tests._machine import this_boot
from tests._old_rows import seed_old_session
from tests._tuner_world import save_machine_session
from tests._unopened import CANNOT_BE_OPENED


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture
def driven(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "drive", lambda argv: calls.append(argv) or 42)
    return calls


def machine_session(db, session_id, status):
    db.save_machine_session(
        session_id,
        status=status,
        config_json="{}",
        machine_json="{}",
        boot_id="b",
        bios_version="bios-1",
        cpu_model="cpu-1",
        context_id=None,
    )


class TestArgHandling:
    @pytest.mark.req("E6.unknown")
    def test_a_mistyped_command_is_refused_by_name_and_never_opens_the_window(self, monkeypatch, capsys):
        from corecycler import main as entry

        monkeypatch.setattr(entry, "setup_logging", lambda: None)
        monkeypatch.setattr(entry, "_bootstrap_sudo_session", lambda: pytest.fail("a mistyped command reached the GUI"))
        monkeypatch.setattr(entry.sys, "argv", ["corecycler", "tnue", "--cores", "0"])
        assert entry.main() == cli.EXIT_REFUSED
        refused = capsys.readouterr().err
        assert refused == (
            f"corecycler: unknown command: tnue\nThe commands are {', '.join(cli.COMMANDS)}."
            " corecycler --help says what each does.\n"
        )

    @pytest.mark.req("E6.unknown")
    @pytest.mark.parametrize("given", [[], ["-platform", "offscreen"]])
    def test_no_command_or_an_option_for_qt_opens_the_window(self, monkeypatch, given):
        from corecycler import main as entry

        class Window(Exception):
            pass

        def opens():
            raise Window

        monkeypatch.setattr(entry, "setup_logging", lambda: None)
        monkeypatch.setattr(entry, "_bootstrap_sudo_session", opens)
        monkeypatch.setattr(entry.sys, "argv", ["corecycler", *given])
        with pytest.raises(Window):
            entry.main()

    @pytest.mark.req("E6.help")
    @pytest.mark.parametrize("command", cli.COMMANDS)
    @pytest.mark.parametrize("asks", [["-h"], ["4", "--help"]])
    def test_a_command_asked_for_help_prints_the_usage_and_does_nothing_else(self, command, asks, driven, capsys):
        assert cli.cli_main([command, *asks]) == cli.EXIT_COMPLETED
        assert capsys.readouterr() == (f"{cli.USAGE}\n", "")
        assert driven == []

    @pytest.mark.req("E6.extra")
    @pytest.mark.parametrize("command", ["doctor", "status"])
    def test_a_word_after_a_command_that_takes_none_is_refused_by_name_and_nothing_is_listed(
        self, command, monkeypatch, capsys
    ):
        monkeypatch.setattr(cli, f"cmd_{command}", lambda: pytest.fail("the command ran over a word it does not take"))
        assert cli.cli_main([command, "4", "--db"]) == cli.EXIT_REFUSED
        assert capsys.readouterr() == ("", f"corecycler {command}: takes no argument: 4 --db\n")

    @pytest.mark.req("E6.words")
    @pytest.mark.parametrize(
        ("given", "refused"),
        [
            (["tune"], "a new session needs --config FILE, --cores or --both SESSION_ID"),
            (["tune", "--bogus"], "unrecognized arguments: --bogus"),
            (["tune", "--cores", "0,a"], "argument --cores: not a list of cores like 0,1,8: '0,a'"),
            (["tune", "--cores", "all"], "argument --cores: not a list of cores like 0,1,8: 'all'"),
            (
                ["resume", "4", "--k1", "3"],
                "--config, --both, --cores and the configuration flags go with a new session only",
            ),
            (
                ["abort", "4", "--take-back"],
                "--take-back goes with resume: it takes back the cores another program wrote",
            ),
            (
                ["validate", "4", "--simulate"],
                "--simulate goes with a new session, which it walks through without writing",
            ),
        ],
    )
    def test_a_refused_option_is_told_under_the_command_that_was_typed(self, given, refused, capsys):
        assert cli.cli_main(given) == cli.EXIT_REFUSED
        said = capsys.readouterr().err
        assert said == f"usage: corecycler --help\ncorecycler {given[0]}: error: {refused}\n"

    def test_the_usage_starts_every_command_s_text_in_one_column(self):
        lines = [line for line in cli.USAGE.splitlines() if re.match(r"  corecycler \S+.*? {2,}\S", line)]
        assert {re.match(r"  corecycler \S+.*? {2,}", line).end() for line in lines} == {35}

    @pytest.mark.parametrize(
        "command",
        ["doctor", "status", "margins", "tune", "resume", "validate", "continue", "restart", "abort", "hang-watch"],
    )
    def test_the_binary_hands_every_command_to_the_cli(self, monkeypatch, command):
        from corecycler import main as entry

        seen = []
        monkeypatch.setattr(entry, "setup_logging", lambda: None)
        monkeypatch.setattr(entry, "_bootstrap_sudo_session", lambda: pytest.fail(f"{command} reached the GUI"))
        monkeypatch.setattr(entry.sys, "argv", ["corecycler", command, "x"])
        monkeypatch.setattr(cli, "cli_main", lambda argv: seen.append(argv) or 9)
        assert entry.main() == 9
        assert seen == [[command, "x"]]

    @pytest.mark.req("L01.15.cli")
    def test_the_usage_names_the_exit_code_of_a_start_that_waits_for_the_acknowledgement(self):
        assert "10 waits for your OK: run again with --acknowledge" in " ".join(cli.USAGE.split())

    @pytest.mark.parametrize("command", cli.SESSION_COMMANDS)
    @pytest.mark.parametrize("rest", [[], ["four"], ["--db", "x.db"], ["-1"]])
    def test_a_session_command_needs_an_id_first(self, command, rest, driven, capsys):
        assert cli.cli_main([command, *rest]) == cli.EXIT_REFUSED
        assert "needs a SESSION_ID first" in capsys.readouterr().err
        assert driven == []


class TestForwarding:
    @pytest.mark.req("E6.cli")
    def test_tune_starts_the_driver_with_writes_on(self, driven):
        assert cli.cli_main(["tune", "--config", "c.json", "--acknowledge"]) == 42
        assert driven == [["--start", "--write", "--config", "c.json", "--acknowledge"]]

    @pytest.mark.req("E6.cli", "L01.write")
    def test_a_simulated_tune_starts_the_driver_without_writes_and_the_driver_takes_it(self, driven):
        from corecycler.tuner import live_hw

        assert cli.cli_main(["tune", "--cores", "0", "--simulate"]) == 42
        assert driven == [["--start", "--cores", "0", "--simulate"]]
        taken = live_hw.parse(driven[0])
        assert (taken.start, taken.simulate, taken.write) == (True, True, False)

    @pytest.mark.req("E6.cli")
    def test_the_usage_names_the_simulated_tune(self):
        assert "--simulate" in cli.USAGE

    @pytest.mark.parametrize("command", cli.SESSION_COMMANDS)
    def test_a_session_command_names_its_session_and_keeps_the_rest(self, command, driven):
        assert cli.cli_main([command, "12", "--db", "x.db"]) == 42
        assert driven == [[f"--{command}", "--session", "12", "--write", "--db", "x.db"]]

    def test_drive_runs_the_live_driver(self, monkeypatch):
        from corecycler.tuner import live_hw

        seen = []
        monkeypatch.setattr(live_hw, "main", lambda *given: seen.append(given) or 7)
        assert cli.drive(["--resume", "--session", "1"]) == 7
        assert cli.drive(["--start", "--write"]) == 7
        assert seen == [
            (["--resume", "--session", "1"], "corecycler resume"),
            (["--start", "--write"], "corecycler tune"),
        ]


def sessions(db, statuses):
    for number, status in enumerate(statuses, start=1):
        machine_session(db, number, status)


class TestResumeInterrupted:
    @pytest.mark.req("INV.L28", "L28.a", "L28.d")
    def test_the_one_interrupted_session_resumes_with_writes_on_and_the_database_is_closed(self, monkeypatch, driven):
        closed = []

        class Own(HistoryDB):
            def close(self):
                closed.append(True)
                super().close()

        own = Own(":memory:")
        sessions(own, ["completed", "running", "paused", "quarantined", "aborted"])
        monkeypatch.setattr("corecycler.history.db.HistoryDB", lambda: own)
        assert cli.cli_main(["resume", "--interrupted"]) == 42
        assert driven == [["--resume", "--session", "2", "--write"]]
        assert closed == [True]

    @pytest.mark.req("INV.L28", "L28.d")
    @pytest.mark.parametrize("statuses", [[], ["paused"], ["completed", "quarantined", "aborted"]])
    def test_without_an_interrupted_session_nothing_resumes_and_the_boot_is_no_failure(
        self, db, driven, capsys, statuses
    ):
        sessions(db, statuses)
        assert cli.cmd_resume_interrupted([], db) == cli.EXIT_COMPLETED
        assert driven == []
        assert capsys.readouterr().out == "corecycler resume: no interrupted session\n"

    @pytest.mark.req("INV.L28", "L28.d")
    def test_two_interrupted_sessions_are_refused_by_name_and_neither_resumes(self, db, driven, capsys):
        sessions(db, ["running", "paused", "running"])
        assert cli.cmd_resume_interrupted([], db) == cli.EXIT_REFUSED
        assert driven == []
        err = capsys.readouterr().err
        assert {int(number) for number in re.findall(r"\b\d+\b", err)} == {1, 3}
        assert "resume one by hand" in err

    @pytest.mark.req("L28.d")
    @pytest.mark.parametrize("extra", [["3"], ["--db", "x.db"]])
    def test_anything_after_interrupted_is_refused_before_the_database_is_opened(
        self, monkeypatch, driven, capsys, extra
    ):
        monkeypatch.setattr("corecycler.history.db.HistoryDB", lambda: pytest.fail("the database was opened"))
        assert cli.cli_main(["resume", "--interrupted", *extra]) == cli.EXIT_REFUSED
        assert driven == []
        err = capsys.readouterr().err
        assert "--interrupted" in err
        assert " ".join(extra) in err

    @pytest.mark.req("L28.d")
    def test_the_boot_unit_retries_exactly_on_the_refused_and_locked_exits(self):
        module = (Path(__file__).parents[1] / "nix" / "module.nix").read_text()
        retried = re.findall(r'RestartForceExitStatus = "([0-9 ]+)";', module)
        assert [sorted(int(code) for code in codes.split()) for codes in retried] == [
            sorted([cli.EXIT_REFUSED, cli.EXIT_LOCKED])
        ]

    @pytest.mark.req("L28.d", "L18.c.unwritable")
    @pytest.mark.parametrize("harm", CANNOT_BE_OPENED)
    @pytest.mark.parametrize("asked", [["resume", "--interrupted"], ["status"], ["margins", "1"], ["split", "1"]])
    def test_a_command_over_a_database_that_cannot_be_opened_is_a_refusal_that_says_why(
        self, monkeypatch, tmp_path, driven, capsys, asked, harm
    ):
        HistoryDB(tmp_path / "history.db").close()
        monkeypatch.setattr("corecycler.history.db._SECOND_WRITER_WAIT_S", 0.1)
        with CANNOT_BE_OPENED[harm](tmp_path) as path:
            monkeypatch.setattr("corecycler.history.db.HistoryDB", partial(HistoryDB, path))
            assert cli.cli_main(asked) == cli.EXIT_REFUSED
        assert driven == []
        said = capsys.readouterr()
        assert said.err.startswith(f"corecycler {asked[0]}: the database could not be opened: ")
        assert (said.err.count("\n"), said.out) == (1, "")

    @pytest.mark.req("T23.history.uncapped")
    def test_an_interrupted_session_older_than_the_newest_fifty_resumes(self, db, driven):
        sessions(db, ["running"] + ["completed"] * 50)
        assert cli.cmd_resume_interrupted([], db) == 42
        assert driven == [["--resume", "--session", "1", "--write"]]


ZERO_SHAPER = "Min 0/0/0, Low 0/0/0, Medium 0/0/0, High 0/0/0, Max 0/0/0"


def session_with_shaper(db, root, shaper):
    from corecycler.tuner.live import Identity, Store

    saved = save_machine_session(db, root, "paused")
    setup = () if shaper is None else (("curve_shaper", shaper),)
    convicted = replace(saved.cores[0], value=-29, fb=-32, crash_count=1)
    deep = replace(saved.config, max_offset=-40)
    recorded = replace(saved, config=deep, setup=setup, cores=(convicted, *saved.cores[1:]))
    Store(db, root / "state", Identity("bios-1", "cpu-1", None)).save(recorded, this_boot())
    return saved.session_id, convicted.core


NO_EVIDENCE = json.dumps({"records": [], "unblamed_corrected": False})


def ran(db, session_id, value, verdict, cells, core=9):
    row = db.insert_tuner_test(session_id, "b", 1, "search", "1t", "1t", core, value, "[]", f"[{core}]", 20.0, "{}")
    if verdict is not None:
        coverage = None if cells is None else json.dumps({str(core): {"cells": cells, "unreadable_s": 0.0}})
        db.end_tuner_test(row, verdict, 20.0, "[]", None, NO_EVIDENCE, "", "[]", "", coverage_json=coverage)
    return row


class TestMargins:
    @pytest.mark.req("A2.margins")
    @pytest.mark.parametrize("shaper", [ZERO_SHAPER, "none on this generation"])
    def test_prints_each_core_s_margin_per_clock_when_the_session_ran_with_no_shaper_offset(
        self, db, tmp_path, capsys, shaper
    ):
        session_id, convicted = session_with_shaper(db, tmp_path, shaper)
        ran(db, session_id, -30, "pass", [[5400, 55, 20.0], [5800, 45, 1.0], [5900, 45, 0.5]])
        ran(db, session_id, -31, "silicon", [[5400, 60, 4.5], [5700, 45, 0.9]])
        ran(db, session_id, -35, "pass", [[5400, 55, 20.0]])
        ran(db, session_id, -33, None, None)
        ran(db, session_id, -29, "pass", None)
        ran(db, session_id, -33, "silicon", [[4800, 50, 3.0]], core=convicted)
        assert cli.cmd_margins([str(session_id)], db) == cli.EXIT_COMPLETED
        assert capsys.readouterr().out.splitlines() == [
            f"core {convicted}",
            "  the session holds -29, failure bound -32, crashes attributed 1",
            "  4800-4900 MHz at 50-55 C: nothing passed above the failure, failed -33 for 3.0 s",
            "core 9",
            "  5400-5500 MHz at 55-65 C: passed -30 for 20.0 s, failed -31 for 4.5 s;"
            " also passed at or below the failure: -35",
            "  5800-5900 MHz at 45-50 C: passed -30 for 1.0 s, no failure",
            "  clock bins under 1.0 s each, not shown: 2",
            "  no verdict (a hang, or a test still running) at -33",
            "  tests without a coverage record: 1",
        ]

    @pytest.mark.req("MARGIN.said")
    @pytest.mark.parametrize(("margin", "final"), [(4, ", final value -25"), (0, "")])
    def test_names_the_final_value_beside_the_one_that_passed_once_the_session_is_completed(
        self, db, tmp_path, capsys, margin, final
    ):
        from corecycler.tuner.live import Identity, Store

        saved = save_machine_session(db, tmp_path, "completed")
        convicted = replace(saved.cores[0], value=-29, fb=-32, crash_count=1)
        config = replace(saved.config, max_offset=-40, safety_margin=margin)
        setup = (("curve_shaper", ZERO_SHAPER),)
        done = replace(saved, config=config, setup=setup, cores=(convicted, *saved.cores[1:]), flow=None)
        Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None)).save(done, this_boot())
        ran(db, saved.session_id, -33, "silicon", [[4800, 50, 3.0]], core=convicted.core)
        assert cli.cmd_margins([str(saved.session_id)], db) == cli.EXIT_COMPLETED
        assert capsys.readouterr().out.splitlines()[1] == (
            f"  the session holds -29{final}, failure bound -32, crashes attributed 1"
        )

    @pytest.mark.req("A2.margins")
    @pytest.mark.parametrize(
        ("shaper", "said"),
        [
            ("Min 0/0/0, Low -30/-27/-12, Medium 0/0/0, High 0/0/0, Max 0/0/0", "Min 0/0/0, Low -30/-27/-12"),
            ("unreadable: the SMU refused the read or its band check failed", "unreadable: the SMU refused"),
            (None, "not recorded"),
        ],
    )
    def test_a_session_run_with_any_other_shaper_is_refused(self, db, tmp_path, capsys, shaper, said):
        session_id, _ = session_with_shaper(db, tmp_path, shaper)
        ran(db, session_id, -30, "pass", [[5400, 55, 20.0]])
        assert cli.cmd_margins([str(session_id)], db) == cli.EXIT_REFUSED
        out = capsys.readouterr()
        assert f"ran with the Curve Shaper {said}" in out.err
        assert out.out == ""

    @pytest.mark.req("SUSPECT.split")
    def test_a_suspect_is_a_failure_unless_the_session_marked_its_outcome_software(self, db, tmp_path, capsys):
        from corecycler.tuner.live import Identity, Store, read_stored
        from tests._machine import this_boot

        session_id, _ = session_with_shaper(db, tmp_path, ZERO_SHAPER)
        stored, _ = read_stored(db, session_id)
        marked = replace(stored, software=("aborted",))
        Store(db, tmp_path / "state", Identity("bios-1", "cpu-1", None)).save(marked, this_boot())
        ran(db, session_id, -30, "pass", [[5400, 55, 20.0]])
        for value, outcome in ((-31, "aborted"), (-32, "hung")):
            row = db.insert_tuner_test(session_id, "b", 1, "search", "1t", "1t", 9, value, "[]", "[9]", 20.0, "{}")
            evidence = json.dumps({"records": [], "unblamed_corrected": False, "suspect": outcome})
            coverage = json.dumps({"9": {"cells": [[5400, 55, 20.0]], "unreadable_s": 0.0}})
            db.end_tuner_test(row, "suspect", 20.0, "[]", None, evidence, "", "[]", "", coverage_json=coverage)
        assert cli.cmd_margins([str(session_id)], db) == cli.EXIT_COMPLETED
        assert "  5400-5500 MHz at 55-60 C: passed -30 for 20.0 s, failed -32 for 20.0 s" in capsys.readouterr().out

    def test_a_session_with_no_single_core_test_says_so(self, db, tmp_path, capsys):
        session_id, _ = session_with_shaper(db, tmp_path, ZERO_SHAPER)
        assert cli.cmd_margins([str(session_id)], db) == cli.EXIT_COMPLETED
        assert capsys.readouterr().out == f"no single-core tests in session {session_id}\n"

    @pytest.mark.parametrize("rest", [[], ["x"], ["1", "2"]])
    def test_needs_exactly_one_session_id(self, db, capsys, rest):
        assert cli.cmd_margins(rest, db) == cli.EXIT_REFUSED
        assert "needs one SESSION_ID" in capsys.readouterr().err

    def test_an_unknown_session_is_refused_by_name(self, db, capsys):
        assert cli.cmd_margins(["99"], db) == cli.EXIT_REFUSED
        assert "session 99 is not stored" in capsys.readouterr().err

    @pytest.mark.req("UNREAD.margins")
    def test_a_session_stored_without_its_base_co_is_refused_by_name(self, db, tmp_path, capsys):
        session_id, _ = session_with_shaper(db, tmp_path, ZERO_SHAPER)
        db._execute_raw(
            "UPDATE tuner_sessions SET machine_json = json_remove(machine_json, '$.base_co') WHERE id = ?",
            (session_id,),
        )
        assert cli.cmd_margins([str(session_id)], db) == cli.EXIT_REFUSED
        out = capsys.readouterr()
        assert out.err == f"corecycler margins: session {session_id} could not be read: KeyError('base_co')\n"
        assert out.out == ""

    @pytest.mark.req("A2.margins")
    @pytest.mark.parametrize(
        "evidence",
        [
            None,
            "not json",
            "[]",
            '{"unblamed_corrected": false}',
            '{"records": [9], "unblamed_corrected": false}',
            '{"records": [{"corrected": true}], "unblamed_corrected": false}',
            '{"records": [{"core": "9", "corrected": true}], "unblamed_corrected": false}',
            '{"records": [{"core": true, "corrected": true}], "unblamed_corrected": false}',
            '{"records": [{"core": 9, "corrected": true}, {"corrected": true}], "unblamed_corrected": false}',
            '{"records": []}',
            '{"records": [], "unblamed_corrected": 0}',
        ],
    )
    def test_a_test_with_a_malformed_evidence_json_is_refused_naming_the_test_and_the_field(
        self, db, tmp_path, capsys, evidence
    ):
        session_id, _ = session_with_shaper(db, tmp_path, ZERO_SHAPER)
        row = ran(db, session_id, -30, "pass", [[5400, 55, 20.0]])
        db._execute_raw("UPDATE tuner_tests SET evidence_json = ? WHERE id = ?", (evidence, row))
        assert cli.cmd_margins([str(session_id)], db) == cli.EXIT_REFUSED
        out = capsys.readouterr()
        assert out.err == (
            f"corecycler margins: session {session_id} could not be read: test {row} has evidence_json {evidence!r},"
            " in no shape a build of this tool writes\n"
        )
        assert out.out == ""

    def test_the_command_reads_the_default_database_and_closes_it(self, monkeypatch, capsys):
        closed = []

        class Own(HistoryDB):
            def close(self):
                closed.append(True)
                super().close()

        monkeypatch.setattr("corecycler.history.db.HistoryDB", lambda: Own(":memory:"))
        assert cli.cli_main(["margins", "7"]) == cli.EXIT_REFUSED
        assert closed == [True]


def split_session(db, root, shaper=ZERO_SHAPER, status="completed", session_id=None, mode=None):
    from corecycler.tuner.live import Identity, Store

    saved = save_machine_session(db, root, status, session_id)
    setup = () if shaper is None else (("curve_shaper", shaper),)
    cores = (replace(saved.cores[0], value=-2), replace(saved.cores[1], value=-1))
    config = saved.config if mode is None else replace(saved.config, mode=mode)
    Store(db, root / "state", Identity("bios-1", "cpu-1", None)).save(
        replace(saved, setup=setup, cores=cores, config=config), this_boot()
    )
    return saved.session_id


def one_core(db, session_id, core, value, verdict, records=()):
    row = db.insert_tuner_test(
        session_id, "b", 1, "search", "1t", "1t", core, value, json.dumps([[core, value]]), f"[{core}]", 20.0, "{}"
    )
    evidence = json.dumps({"records": [{"core": found} for found in records], "unblamed_corrected": False})
    coverage = json.dumps({str(core): {"cells": [[5500, 55, 20.0]], "unreadable_s": 0.0}})
    db.end_tuner_test(row, verdict, 20.0, "[]", None, evidence, "", "[]", "", coverage_json=coverage)
    return row


SPLIT_TAIL = [
    "Curve Shaper in the BIOS order, each band at -5 C/50 C/90 C:",
    "  Min 0/0/0",
    "  Low 0/0/0",
    "  Medium 0/0/0",
    "  High 0/0/0",
]
LEFT_AT_ZERO = [
    "  Min and Low left at 0: no load here reaches them, so they wait for one that measures them",
    "  Medium left at 0: the all-core load runs there, and the CO is its limit",
    "  High left at 0: no test holds the 4T to 8T load High acts under, so it waits for one that measures it",
    "  Max at -5 C left at 0: never reached here, only inferred, and a cooler core then runs a shallower offset",
    "  Max at 90 C left at 0: no single-core test is proven that hot yet, so Both mode's proof reaches it first",
]


class TestSplit:
    @pytest.mark.req("A2.split")
    def test_prints_the_co_per_core_and_the_value_max_takes_bound_by_the_closest_core(self, db, tmp_path, capsys):
        session_id = split_session(db, tmp_path)
        failed = one_core(db, session_id, 0, -6, "silicon")
        one_core(db, session_id, 0, -5, "pass")
        one_core(db, session_id, 1, -4, "pass")
        assert cli.cmd_split([str(session_id)], db) == cli.EXIT_COMPLETED
        assert capsys.readouterr().out.splitlines() == [
            "CO per core, as the session holds it after its all-core stages:",
            f"  core 0: CO -2, single-core limit -5, above its failure at -6 in test {failed} (search)",
            "  core 1: CO -1, single-core limit -4",
            *SPLIT_TAIL,
            "  Max 0/-3/0",
            *LEFT_AT_ZERO,
            "binding core 0, core 1: gap 3 between CO and single-core limit, the smallest of any core",
            "computed, not applied: Both mode proves it before it is used",
        ]

    @pytest.mark.req("A2.split")
    def test_names_a_core_whose_co_lies_past_its_limit_and_holds_max_at_0(self, db, tmp_path, capsys):
        session_id = split_session(db, tmp_path)
        one_core(db, session_id, 0, -1, "pass")
        one_core(db, session_id, 1, -3, "pass")
        assert cli.cmd_split([str(session_id)], db) == cli.EXIT_COMPLETED
        lines = capsys.readouterr().out.splitlines()
        assert lines[1:3] == [
            "  core 0: CO -2, single-core limit -1, its CO past that limit",
            "  core 1: CO -1, single-core limit -3",
        ]
        assert "  Max 0/0/0" in lines
        assert "binding core 0: gap -1 between CO and single-core limit, the smallest of any core" in lines

    @pytest.mark.req("A2.split")
    @pytest.mark.parametrize(
        ("shaper", "said"),
        [
            ("Min 0/0/0, Low -30/-27/-12, Medium 0/0/0, High 0/0/0, Max 0/0/0", "ran with the Curve Shaper Min 0/0/0,"),
            (None, "ran with the Curve Shaper not recorded, so its offsets are not the whole offset"),
            ("none on this generation", "ran on a CPU without a Curve Shaper, so there is no Shaper to split into"),
        ],
    )
    def test_a_session_run_with_any_other_shaper_or_none_is_refused(self, db, tmp_path, capsys, shaper, said):
        session_id = split_session(db, tmp_path, shaper)
        one_core(db, session_id, 0, -5, "pass")
        one_core(db, session_id, 1, -4, "pass")
        assert cli.cmd_split([str(session_id)], db) == cli.EXIT_REFUSED
        out = capsys.readouterr()
        assert out.err.startswith(f"corecycler split: session {session_id} {said}")
        assert out.out == ""

    @pytest.mark.req("A2.split")
    def test_a_session_that_continues_another_is_refused_naming_it(self, db, tmp_path, capsys):
        parent = split_session(db, tmp_path, session_id=5)
        child = split_session(db, tmp_path, session_id=6)
        db.link_session(child, parent, "continue")
        one_core(db, child, 0, -5, "pass")
        one_core(db, child, 1, -4, "pass")
        assert cli.cmd_split([str(child)], db) == cli.EXIT_REFUSED
        assert capsys.readouterr().err == (
            "corecycler split: session 6 continues session 5, so its own tests do not hold every value it carries\n"
        )

    @pytest.mark.req("A2.both.session")
    def test_a_session_that_ran_in_both_mode_is_refused_since_its_tests_ran_with_the_shaper(self, db, tmp_path, capsys):
        from corecycler.tuner.machine.types import Mode

        session_id = split_session(db, tmp_path, mode=Mode.BOTH)
        one_core(db, session_id, 0, -5, "pass")
        one_core(db, session_id, 1, -4, "pass")
        assert cli.cmd_split([str(session_id)], db) == cli.EXIT_REFUSED
        assert capsys.readouterr().err == (
            f"corecycler split: session {session_id} ran in both mode, so its offsets are not the CO alone\n"
        )

    @pytest.mark.req("A2.both.session")
    def test_a_both_session_run_with_another_shaper_is_refused_for_its_mode_first(self, db, tmp_path, capsys):
        from corecycler.tuner.machine.types import Mode

        shaper = "Min 0/0/0, Low -30/-27/-12, Medium 0/0/0, High 0/0/0, Max 0/0/0"
        session_id = split_session(db, tmp_path, shaper, mode=Mode.BOTH)
        assert cli.cmd_split([str(session_id)], db) == cli.EXIT_REFUSED
        assert capsys.readouterr().err == (
            f"corecycler split: session {session_id} ran in both mode, so its offsets are not the CO alone\n"
        )

    @pytest.mark.req("A2.split")
    @pytest.mark.parametrize(
        ("shaper", "said"),
        [
            ("Min 0/0/0, Low -30/-27/-12, Medium 0/0/0, High 0/0/0, Max 0/0/0", "ran with the Curve Shaper Min 0/0/0,"),
            ("none on this generation", "continues session 5, so its own tests do not hold every value it carries"),
        ],
    )
    def test_a_continued_session_names_another_shaper_first_and_a_cpu_without_one_last(
        self, db, tmp_path, capsys, shaper, said
    ):
        parent = split_session(db, tmp_path, session_id=5)
        child = split_session(db, tmp_path, shaper, session_id=6)
        db.link_session(child, parent, "continue")
        assert cli.cmd_split([str(child)], db) == cli.EXIT_REFUSED
        assert capsys.readouterr().err.startswith(f"corecycler split: session 6 {said}")

    @pytest.mark.req("A2.split")
    @pytest.mark.parametrize("origin", ["restart", "continue"])
    def test_a_session_restarted_from_another_or_one_another_continues_is_read_from_its_own_tests(
        self, db, tmp_path, capsys, origin
    ):
        parent = split_session(db, tmp_path, session_id=5)
        child = split_session(db, tmp_path, session_id=6)
        db.link_session(child, parent, origin)
        read = child if origin == "restart" else parent
        one_core(db, read, 0, -5, "pass")
        one_core(db, read, 1, -4, "pass")
        assert cli.cmd_split([str(read)], db) == cli.EXIT_COMPLETED
        assert [record.id for record in db.list_machine_sessions()] == [6, 5]

    def test_a_split_the_session_cannot_give_is_refused_with_its_reason(self, db, tmp_path, capsys):
        session_id = split_session(db, tmp_path, status="paused")
        assert cli.cmd_split([str(session_id)], db) == cli.EXIT_REFUSED
        assert capsys.readouterr().err == (
            f"corecycler split: session {session_id} is paused, not completed, so its CO is not proven all-core\n"
        )

    def test_a_test_with_evidence_in_no_shape_a_build_writes_is_refused_naming_it(self, db, tmp_path, capsys):
        session_id = split_session(db, tmp_path)
        row = one_core(db, session_id, 0, -5, "pass")
        db._execute_raw("UPDATE tuner_tests SET evidence_json = '[]' WHERE id = ?", (row,))
        assert cli.cmd_split([str(session_id)], db) == cli.EXIT_REFUSED
        assert capsys.readouterr().err == (
            f"corecycler split: session {session_id} could not be read: test {row} has evidence_json '[]',"
            " in no shape a build of this tool writes\n"
        )

    @pytest.mark.parametrize("rest", [[], ["x"], ["1", "2"]])
    def test_needs_exactly_one_session_id(self, db, capsys, rest):
        assert cli.cmd_split(rest, db) == cli.EXIT_REFUSED
        assert capsys.readouterr().err == "corecycler split: needs one SESSION_ID; corecycler status lists them\n"

    def test_an_unknown_session_is_refused_by_name(self, db, capsys):
        assert cli.cmd_split(["99"], db) == cli.EXIT_REFUSED
        assert capsys.readouterr().err == "corecycler split: session 99 is not stored\n"

    def test_the_command_reads_the_default_database_and_closes_it(self, monkeypatch):
        closed = []

        class Own(HistoryDB):
            def close(self):
                closed.append(True)
                super().close()

        monkeypatch.setattr("corecycler.history.db.HistoryDB", lambda: Own(":memory:"))
        assert cli.cli_main(["split", "7"]) == cli.EXIT_REFUSED
        assert closed == [True]


class TestStatus:
    def test_empty_db(self, db, capsys):
        assert cli.cmd_status(db) == cli.EXIT_COMPLETED
        assert capsys.readouterr().out == "no tuning sessions\n"

    def test_lists_machine_sessions_newest_first_with_link_and_where_each_stands(self, db, capsys):
        machine_session(db, 1, "superseded")
        machine_session(db, 2, "paused")
        db.link_session(2, 1, "continue")
        db.insert_tuner_event(1, "started")
        db.insert_tuner_event(1, "superseded by session 2 (continue)")
        assert cli.cmd_status(db) == cli.EXIT_COMPLETED
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 2
        assert lines[0].startswith("   2  paused ")
        assert lines[0].endswith("continue of 1  ")
        assert lines[1].startswith("   1  superseded ")
        assert lines[1].endswith("  superseded by session 2 (continue)")

    @pytest.mark.req("EVENTS.paused")
    def test_a_session_is_listed_with_the_line_that_says_why_it_stands_as_it_does_and_a_running_one_with_its_last(
        self, db, capsys
    ):
        lines = (("paused", "user: paused"), ("quarantined", "3 crashes in a row"), ("judged", "core 5 at -20"))
        for number, status in enumerate(("paused", "quarantined", "running"), start=1):
            machine_session(db, number, status)
            for kind, message in lines:
                db.insert_tuner_event(number, message, severity=kind)
        assert cli.cmd_status(db) == cli.EXIT_COMPLETED
        said = [line.rpartition("  ")[2] for line in capsys.readouterr().out.splitlines()]
        assert said == ["core 5 at -20", "3 crashes in a row", "user: paused"]

    @pytest.mark.req("T23.history.uncapped")
    def test_every_session_is_listed(self, db, capsys):
        for number in range(1, 52):
            machine_session(db, number, "paused")
        assert cli.cmd_status(db) == cli.EXIT_COMPLETED
        lines = capsys.readouterr().out.splitlines()
        assert [int(line.split()[0]) for line in lines] == list(range(51, 0, -1))

    def test_old_engine_sessions_are_not_listed(self, db, capsys):
        seed_old_session(db)
        assert cli.cmd_status(db) == cli.EXIT_COMPLETED
        assert capsys.readouterr().out == "no tuning sessions\n"

    def test_opens_and_closes_its_own_db(self, monkeypatch):
        closed = []

        class Own(HistoryDB):
            def close(self):
                closed.append(True)
                super().close()

        monkeypatch.setattr("corecycler.history.db.HistoryDB", lambda: Own(":memory:"))
        assert cli.cli_main(["status"]) == cli.EXIT_COMPLETED
        assert closed == [True]


class TestDoctor:
    def _resolutions(self, present):
        from corecycler.config import tools

        return [
            tools.Resolution(
                key,
                Path(f"/usr/bin/{key}") if key in present else None,
                tools.ORIGIN_PATH if key in present else tools.ORIGIN_ABSENT,
                None if key in present else "not found on PATH",
            )
            for key in tools.TOOLS
        ]

    def test_dispatches(self, monkeypatch):
        seen = []
        monkeypatch.setattr(cli, "cmd_doctor", lambda: seen.append("d") or 0)
        assert cli.cli_main(["doctor"]) == 0
        assert seen == ["d"]

    def test_report_groups_tools_and_names_where_each_resolved(self):
        lines = cli.doctor_lines(self._resolutions({"stress-ng", "setpriv"}), [])
        assert "backend" in lines
        assert "core" in lines
        assert "optional" in lines
        assert any("stress-ng" in ln and "/usr/bin/stress-ng" in ln for ln in lines)
        assert any("mprime" in ln and "not found on PATH" in ln for ln in lines)
        assert lines[-1] == "doctor: ok"

    def test_report_lists_a_candidate_for_an_absent_tool(self, exec_tmp_path, tool_search_roots):
        binary = exec_tmp_path / "y-cruncher" / "y-cruncher"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        tool_search_roots.append(exec_tmp_path)
        lines = cli.doctor_lines(self._resolutions({"setpriv"}), [])
        assert f"    candidate: {binary}" in lines

    def test_report_ends_in_the_unmet_requirements(self):
        lines = cli.doctor_lines(self._resolutions(set()), ["setpriv is required"])
        assert lines[-1] == "doctor: FAILED -- setpriv is required"

    def test_root_is_told_that_sudo_scrubbed_the_path(self, monkeypatch):
        from corecycler.config import tools

        monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
        assert tools.SUDO_PATH_NOTE in cli.doctor_lines(self._resolutions({"setpriv"}), [])

    def test_a_usable_system_exits_zero(self, monkeypatch, capsys):
        monkeypatch.setattr(
            cli.tools,
            "report",
            lambda: self._resolutions({"stress-ng", "systemd-run", "setpriv"}),
        )
        assert cli.cmd_doctor() == cli.EXIT_COMPLETED
        assert "doctor: ok" in capsys.readouterr().out

    def test_a_system_without_a_backend_is_refused(self, monkeypatch, capsys):
        monkeypatch.setattr(cli.tools, "report", lambda: self._resolutions({"setpriv"}))
        assert cli.cmd_doctor() == cli.EXIT_REFUSED
        assert "doctor: FAILED" in capsys.readouterr().out


class ShaperSmu:
    def __init__(self, problem=None):
        self.problem, self.written, self.sent_back = problem, [], []

    def set_curve_shaper(self, bands):
        if any(len(band) != 3 for band in bands):
            raise ValueError("a Curve Shaper is five bands of three margins within -50..30")
        self.written.append(bands)
        return self.problem

    def put_back_curve_shaper(self, bands):
        problem = self.set_curve_shaper(bands)
        self.sent_back.append(bands)
        return problem


@pytest.fixture
def shaper(monkeypatch):
    from contextlib import contextmanager

    from corecycler.engine import topology
    from corecycler.smu import writer_lock
    from corecycler.tuner import live_hw

    state = {"smu": ShaperSmu(), "busy": False}

    @contextmanager
    def lock():
        if state["busy"]:
            raise writer_lock.WriterBusy("another CO writer holds tuner.lock")
        yield

    monkeypatch.setattr(topology, "detect_topology", lambda: "topology")
    monkeypatch.setattr(live_hw, "build_smu", lambda topo, writes: state.update(writes=writes) or state["smu"])
    monkeypatch.setattr(live_hw, "shaper_fact", lambda smu: f"table after {len(smu.written)} writes")
    monkeypatch.setattr(writer_lock, "co_writer", lock)
    return state


ZERO = ["0/0/0"] * 5


@pytest.mark.parametrize(
    ("argv", "busy", "problem", "code", "written", "writes"),
    [
        ([], False, None, cli.EXIT_COMPLETED, [], False),
        (["--set", *ZERO], False, None, cli.EXIT_COMPLETED, [((0, 0, 0),) * 5], True),
        (["--set", *ZERO], True, None, cli.EXIT_LOCKED, [], True),
        (["--set", *ZERO], False, "the SMU refused band Min", cli.EXIT_REFUSED, [((0, 0, 0),) * 5], True),
        (["--set", "0/0/-1", *ZERO[1:]], False, None, cli.EXIT_COMPLETED, [((0, 0, -1), *((0, 0, 0),) * 4)], True),
        (["--set", *ZERO[1:], "1/0/0"], False, "no reading", cli.EXIT_REFUSED, [(*((0, 0, 0),) * 4, (1, 0, 0))], True),
        (["--set", *ZERO[:4]], False, None, cli.EXIT_REFUSED, [], None),
        (["--set", "a/0/0", *ZERO[1:]], False, None, cli.EXIT_REFUSED, [], True),
        (["--set", "0/0", *ZERO[1:]], False, None, cli.EXIT_REFUSED, [], True),
    ],
)
def test_the_shaper_command_prints_or_sets_the_table_and_refuses_what_it_cannot_do(
    shaper, capsys, argv, busy, problem, code, written, writes
):
    shaper["busy"], shaper["smu"].problem = busy, problem
    assert cli.cli_main(["shaper", *argv]) == code
    assert shaper["smu"].written == written
    assert shaper["smu"].sent_back == [bands for bands in written if not any(chain.from_iterable(bands))]
    assert shaper.get("writes") is writes
    out = capsys.readouterr()
    if code == cli.EXIT_COMPLETED:
        assert out.out == f"table after {len(written)} writes\n"
    else:
        assert out.err.startswith("corecycler shaper: ")


def test_the_shaper_command_refuses_without_an_smu(shaper, capsys):
    shaper["smu"] = None
    assert cli.cli_main(["shaper"]) == cli.EXIT_REFUSED
    assert "the SMU or its core map is unavailable" in capsys.readouterr().err

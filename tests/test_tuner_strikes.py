from __future__ import annotations

import json
from dataclasses import dataclass, replace

import pytest

from corecycler.tuner.live import UnreadableEvidenceError, margins, split, stored_from_json, stored_to_json
from corecycler.tuner.machine import session
from corecycler.tuner.machine.session import transition
from corecycler.tuner.machine.types import (
    Commit,
    ContinueOnSetup,
    CrashEvidenceRead,
    Evidence,
    Group,
    Lifecycle,
    Load,
    PauseReason,
    Phase,
    Report,
    RestartOnSetup,
    Resume,
    SessionState,
    Stage,
    StartBoth,
    ValidateProfile,
    WorkerReported,
)
from tests._tuner_world import Broken, Close, PauseRequest, Struck, fresh, run_to_rest, start, table
from tests.test_tuner_both import completed_parent
from tests.test_tuner_live import FakeHardware, FakeRunner, config, rig, rows, single_core_row
from tests.test_tuner_split import FAST
from tests.test_tuner_split import session as completed_session


def suspect(outcome: str = "aborted", evidence: tuple[Evidence, ...] = ()) -> Report:
    return Report(Group.SUSPECT, 5.0, evidence=evidence, detail=f"{outcome}: injected", suspect=outcome)


def until(fake, wanted):
    if fake.state.lifecycle is Lifecycle.IDLE:
        start(fake)
    while fake.worker is None or not wanted(fake.worker.spec, fake.state):
        assert fake.progress()
    return fake.worker.spec


def proving(spec, state) -> bool:
    record = state.core(spec.core)
    return spec.stage is Stage.SEARCH and record.phase is Phase.PROVE and record.count >= 1


def in_stage(stage: Stage):
    return lambda spec, _state: spec.stage is stage


def at_stock_alone(spec, _state) -> bool:
    return spec.stage is Stage.LIVE1 and spec.value == 0


def anything(_spec, _state) -> bool:
    return True


def where(fake, core: int) -> tuple:
    record = fake.state.core(core)
    return record.value, record.fb, record.count, record.phase


def walker(**cfg):
    return fresh(2, [-12, -6], 1, **{"max_offset": -20, "k_1t": 3, **cfg})


@pytest.mark.req("SUSPECT.strike")
def test_the_first_suspect_at_a_core_and_value_is_retried_and_the_second_fails_the_value_whatever_its_outcome():
    fake = walker()
    spec = until(fake, proving)
    before = where(fake, spec.core)
    fake.deliver(suspect("aborted"))
    assert where(fake, spec.core) == before
    assert fake.state.strikes == (("aborted", ((spec.core, spec.value),)),)
    again = until(fake, anything)
    assert (again.core, again.value, again.stage) == (spec.core, spec.value, Stage.SEARCH)
    fake.deliver(suspect("hung"))
    record = fake.state.core(spec.core)
    assert (record.value, record.fb) == (spec.value + 1, spec.value)
    assert fake.state.strikes == (("aborted", ((spec.core, spec.value),)),)


@pytest.mark.req("SUSPECT.strike")
def test_a_strike_waits_through_passes_for_the_second_suspect_there_and_one_elsewhere_is_a_first_of_its_own():
    fake = walker(k_1t=4)
    spec = until(fake, proving)
    fake.deliver(suspect())
    assert until(fake, anything) == spec
    fake.deliver()
    elsewhere = until(fake, lambda found, _: (found.core, found.value) != (spec.core, spec.value))
    before = where(fake, elsewhere.core)
    fake.deliver(suspect())
    assert where(fake, elsewhere.core) == before
    assert fake.state.strikes == (
        ("aborted", ((spec.core, spec.value),)),
        ("aborted", ((elsewhere.core, elsewhere.value),)),
    )
    until(fake, lambda found, _: (found.core, found.value) == (spec.core, spec.value))
    fake.deliver(suspect("soft_lockup"))
    record = fake.state.core(spec.core)
    assert (record.value, record.fb) == (spec.value + 1, spec.value)


@pytest.mark.req("SUSPECT.strike")
def test_a_second_suspect_on_one_live1_slot_backs_its_core_off_and_the_first_is_retried_at_the_same_index():
    fake = walker(k_1t=2)
    spec = until(fake, in_stage(Stage.LIVE1))
    index, bound = fake.state.flow.live1.index, fake.state.core(spec.core).fb
    fake.deliver(suspect("soft_lockup"))
    assert (fake.state.core(spec.core).value, fake.state.core(spec.core).fb) == (spec.value, bound)
    again = until(fake, anything)
    assert (again.core, again.value, again.stage, fake.state.flow.live1.index) == (
        spec.core,
        spec.value,
        Stage.LIVE1,
        index,
    )
    fake.deliver(suspect("soft_lockup"))
    record = fake.state.core(spec.core)
    assert (record.value, record.fb) == (spec.value + 1, spec.value)


@pytest.mark.req("SUSPECT.allcore")
def test_a_second_suspect_at_one_all_core_vector_is_its_unnamed_failure_remembered_and_bisected():
    fake = walker(k_1t=2)
    spec = until(fake, in_stage(Stage.STEADY))
    held = {r.core: r.value for r in fake.state.cores}
    fake.deliver(suspect("hung"))
    assert (fake.state.flow.stage, fake.state.failed_vectors) == (Stage.STEADY, ())
    assert fake.state.strikes == (("hung", spec.vector),)
    again = until(fake, anything)
    assert (again.stage, again.vector) == (Stage.STEADY, spec.vector)
    fake.deliver(suspect("aborted"))
    assert (fake.state.flow.stage, fake.state.failed_vectors) == (Stage.BISECT, (spec.vector,))
    assert {r.core: r.value for r in fake.state.cores} == held


@pytest.mark.req("SUSPECT.allcore")
@pytest.mark.parametrize("load", [Load.HOT, Load.BURST, Load.WARM, Load.IDLE, Load.MEMORY, Load.SOAK])
def test_a_first_suspect_at_every_all_core_load_strikes_its_whole_vector(load):
    fake = walker(k_1t=2)
    spec = until(fake, lambda found, _: found.load is load)
    fake.deliver(suspect("hung"))
    assert fake.state.strikes == (("hung", spec.vector),)


@pytest.mark.req("SUSPECT.allcore")
def test_a_first_suspect_in_a_one_core_bisect_slot_strikes_the_slot_s_whole_vector():
    fake = fresh(3, [-12, -6, -8], 1, max_offset=-20, k_1t=2)
    until(fake, in_stage(Stage.LIVE1))
    fake.crash()
    fake.post(Resume(1))
    slot = until(fake, lambda found, _: found.stage is Stage.BISECT and any(value for _, value in found.vector))
    assert slot.load is Load.ONE_T
    fake.deliver(suspect("hung"))
    assert fake.state.strikes == (("hung", slot.vector),)


@pytest.mark.req("SUSPECT.stock", "SUSPECT.allcore")
def test_a_suspect_with_every_core_at_its_baseline_marks_its_outcome_software_and_it_never_strikes_again():
    fake = walker(k_1t=2)
    until(fake, in_stage(Stage.STEADY))
    fake.deliver(Report(Group.SILICON, 30.0))
    baseline = until(fake, in_stage(Stage.BISECT))
    assert dict(baseline.vector) == {0: 0, 1: 0}
    fake.deliver(suspect("aborted"))
    assert (fake.state.software, fake.state.strikes, fake.state.flow.stage) == (("aborted",), (), Stage.BISECT)
    assert until(fake, anything) == baseline
    slot = until(fake, lambda found, _: found.stage is Stage.BISECT and any(value for _, value in found.vector))
    for _ in range(2):
        fake.deliver(suspect("aborted"))
        assert (fake.state.software, fake.state.strikes) == (("aborted",), ())
        assert until(fake, anything) == slot
    fake.deliver(suspect("hung"))
    assert (fake.state.software, fake.state.strikes) == (("aborted",), (("hung", slot.vector),))


@pytest.mark.req("SUSPECT.stock")
def test_a_suspect_at_a_core_s_baseline_value_alone_marks_its_outcome_software_and_is_retried():
    fake = fresh(2, [-6, 0], 1, max_offset=-8, k_1t=2)
    stock = until(fake, at_stock_alone)
    fake.deliver(suspect("hung"))
    assert (fake.state.software, fake.state.strikes) == (("hung",), ())
    again = until(fake, anything)
    assert (again.core, again.value, again.stage) == (stock.core, 0, Stage.LIVE1)
    fake.deliver(suspect("aborted"))
    assert fake.state.software == ("aborted", "hung")


@pytest.mark.req("SUSPECT.stock")
def test_an_outcome_marked_software_no_longer_counts_its_earlier_strike_and_never_strikes():
    fake = walker()
    spec = until(fake, proving)
    here = ((spec.core, spec.value),)
    fake.state = replace(fake.state, strikes=(("aborted", here),), software=("aborted",))
    fake.struck = Struck(frozenset({"aborted"}), frozenset({("aborted", here)}))
    before = where(fake, spec.core)
    fake.deliver(suspect("aborted"))
    assert (where(fake, spec.core), fake.state.strikes) == (before, (("aborted", here),))
    until(fake, anything)
    fake.deliver(suspect("hung"))
    assert (where(fake, spec.core), fake.state.strikes) == (before, (("aborted", here), ("hung", here)))


@pytest.mark.req("SUSPECT.stock")
def test_an_outcome_marked_software_is_retried_even_where_another_outcome_struck_first():
    fake = walker()
    spec = until(fake, proving)
    here = ((spec.core, spec.value),)
    fake.state = replace(fake.state, strikes=(("hung", here),), software=("aborted",))
    fake.struck = Struck(frozenset({"aborted"}), frozenset({("hung", here)}))
    before = where(fake, spec.core)
    fake.deliver(suspect("aborted"))
    assert (where(fake, spec.core), fake.state.strikes, fake.state.software) == (
        before,
        (("hung", here),),
        ("aborted",),
    )


@pytest.mark.req("SUSPECT.stock")
def test_a_suspect_at_the_baseline_under_a_curve_shaper_table_strikes_and_marks_nothing():
    fake = fresh(2, [-6, 0], 1, max_offset=-8, k_1t=2)
    stock = until(fake, at_stock_alone)
    reported = WorkerReported(fake.worker.token, suspect())
    shaped = transition(replace(fake.state, shaper=table(-3)), reported, fake.world()).state
    assert (shaped.software, shaped.strikes) == ((), (("aborted", ((stock.core, 0),)),))
    plain = transition(fake.state, reported, fake.world()).state
    assert (plain.software, plain.strikes) == (("aborted",), ())


@pytest.mark.req("SUSPECT.mce")
def test_a_suspect_with_a_record_on_the_tested_core_fails_it_at_once_and_strikes_nothing():
    fake = walker()
    spec = until(fake, proving)
    fake.deliver(suspect(evidence=(Evidence(spec.core, True),)))
    record = fake.state.core(spec.core)
    assert (record.value, record.fb, fake.state.strikes) == (spec.value + 1, spec.value, ())


@pytest.mark.req("SUSPECT.mce")
def test_a_suspect_with_a_record_on_another_core_leaves_the_record_to_judge_and_strikes_nothing():
    fake = walker(k_1t=2)
    spec = until(fake, in_stage(Stage.LIVE1))
    other = next(r.core for r in fake.state.cores if r.core != spec.core)
    held = fake.state.core(other).value
    fake.deliver(suspect(evidence=(Evidence(other, False),)))
    assert fake.state.strikes == ()
    assert (fake.state.core(spec.core).value, fake.state.core(other).fb) == (spec.value, held)


@pytest.mark.req("SUSPECT.mce", "SUSPECT.allcore")
def test_an_all_core_suspect_with_a_record_backs_the_named_core_off_and_strikes_nothing():
    fake = walker(k_1t=2)
    until(fake, in_stage(Stage.STEADY))
    held = fake.state.core(0).value
    fake.deliver(suspect(evidence=(Evidence(0, False),)))
    assert (fake.state.strikes, fake.state.failed_vectors, fake.state.flow.stage) == ((), (), Stage.STEADY)
    assert fake.state.core(0).fb == held


@pytest.mark.req("SUSPECT.carry")
@pytest.mark.parametrize("away", ["close", "dead boot", "pause", "no verdict pause"])
def test_a_strike_outlives_the_process_so_the_second_suspect_after_a_resume_fails_the_value(away):
    fake = walker(apparatus_retries=0 if away == "no verdict pause" else 3)
    spec = until(fake, proving)
    if away == "pause":
        fake.post(PauseRequest())
    fake.deliver(suspect())
    if away == "close":
        fake.post(Close())
    if away == "dead boot":
        fake.crash()
    else:
        assert fake.db.status == "paused"
        fake.new_process()
    assert fake.db.strikes == (("aborted", ((spec.core, spec.value),)),)
    fake.post(Resume(1))
    again = until(fake, anything)
    assert (again.core, again.value) == (spec.core, spec.value)
    fake.deliver(suspect("hung"))
    record = fake.state.core(spec.core)
    assert (record.value, record.fb) == (spec.value + 1, spec.value)


@pytest.mark.req("SUSPECT.carry")
@pytest.mark.parametrize(
    ("choice", "kept"),
    [(ContinueOnSetup(2), True), (RestartOnSetup(2, acknowledged=True), False)],
    ids=["continue", "restart"],
)
def test_a_continue_keeps_the_strikes_and_marks_and_a_restart_starts_with_none(choice, kept):
    fake = walker()
    until(fake, proving)
    fake.deliver(suspect())
    fake.state = replace(fake.state, software=("hung",))
    fake.struck = replace(fake.struck, software=frozenset({"hung"}))
    fake.post(PauseRequest())
    marks = (fake.db.strikes, fake.db.software)
    assert marks[0] and marks[1] == ("hung",)
    fake.setup = (("bios", "B"),)
    fake.new_process()
    fake.post(Resume(1))
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    fake.post(choice)
    assert fake.state.session_id == 2
    assert (fake.state.strikes, fake.state.software) == (marks if kept else ((), ()))


@pytest.mark.req("SUSPECT.carry")
def test_a_validation_keeps_its_session_s_strikes_and_marks():
    fake = fresh(1, [-3], 1, max_offset=-5, k_1t=1, wait_between_cores_s=0.0)
    start(fake)
    run_to_rest(fake, 5000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    marks = ((("hung", ((0, -2),)),), ("aborted",))
    fake.db = replace(fake.db, strikes=marks[0], software=marks[1])
    fake.struck = fake.struck_stored = Struck(frozenset(marks[1]), frozenset(marks[0]))
    fake.new_process()
    fake.post(ValidateProfile(1))
    assert (fake.state.lifecycle, fake.state.strikes, fake.state.software) == (Lifecycle.RUNNING, *marks)


@pytest.mark.req("SUSPECT.carry")
def test_a_reengage_keeps_the_quarantined_session_s_strikes_and_marks():
    fake = walker()
    start(fake)
    marks = ((("aborted", ((0, -5),)),), ("hung",))
    quarantined = replace(fake.db, status="quarantined", flow=None, strikes=marks[0], software=marks[1])
    world = replace(fake.world(), stored=quarantined, held_session=None)
    reads = tuple((core, 0) for core, _ in world.cpus_of)
    read = CrashEvidenceRead(Resume(1, reengage=True), False, True, False, co_now=reads)
    reengaged = transition(SessionState(next_token=9), read, world).state
    assert (reengaged.strikes, reengaged.software) == marks


@pytest.mark.req("SUSPECT.carry")
def test_a_both_session_starts_with_no_strike_or_mark_of_its_parent():
    fake = completed_parent()
    fake.db = replace(fake.db, strikes=(("hung", ((0, -1),)),), software=("aborted",))
    fake.post(StartBoth(1, 2, 7))
    assert (fake.state.lifecycle, fake.state.strikes, fake.state.software) == (Lifecycle.RUNNING, (), ())


def stored_with_marks():
    fake = fresh(2, [-6, -6], 2, max_offset=-8, k_1t=1, k_2t=1, wait_between_cores_s=0.0)
    spec = until(fake, in_stage(Stage.SEARCH))
    fake.deliver(suspect())
    assert fake.db.strikes == (("aborted", ((spec.core, spec.value),)),)
    every = (("hung", ((0, -3), (1, -2))), ("soft_lockup", ((1, 0),)))
    return replace(fake.db, strikes=(*fake.db.strikes, *every), software=("hung", "soft_lockup"))


@pytest.mark.req("SUSPECT.stored")
@pytest.mark.parametrize(
    "software", [("hung", "soft_lockup"), ("aborted", "hung", "soft_lockup")], ids=["some outcomes", "every outcome"]
)
def test_strikes_and_marks_survive_the_session_file_and_an_older_file_has_none(software):
    st = replace(stored_with_marks(), software=software)
    raw = json.loads(json.dumps(stored_to_json(st)))
    assert stored_from_json(raw, continued=False) == st
    del raw["strikes"], raw["software"]
    assert stored_from_json(raw, continued=False) == replace(st, strikes=(), software=())


@pytest.mark.req("SUSPECT.stored")
@pytest.mark.parametrize(
    ("name", "written"),
    [
        pytest.param("strikes", 5, id="strikes: not a list"),
        pytest.param("strikes", [["aborted"]], id="strikes: an outcome with no place"),
        pytest.param("strikes", [["pass", [[0, -3]]]], id="strikes: an outcome no suspect"),
        pytest.param("strikes", [[["aborted"], [[0, -3]]]], id="strikes: an outcome in a list"),
        pytest.param("strikes", [["aborted", []]], id="strikes: an empty place"),
        pytest.param("strikes", [["aborted", [[9, -3]]]], id="strikes: a core the session does not own"),
        pytest.param("strikes", [["aborted", [[True, -3]]]], id="strikes: a core true"),
        pytest.param("strikes", [["aborted", [[1, -3], [0, -3]]]], id="strikes: the cores out of order"),
        pytest.param("strikes", [["aborted", [[0, -3], [1, -2], [1, -2]]]], id="strikes: a core twice"),
        pytest.param("strikes", [["aborted", [[0, "-3"]]]], id="strikes: a value in text"),
        pytest.param("strikes", [["aborted", [[0, True]]]], id="strikes: a value true"),
        pytest.param("strikes", [["aborted", [[0, -3.0]]]], id="strikes: a value not an integer"),
        pytest.param("strikes", [["aborted", [[0, 1]]]], id="strikes: a value above 0"),
        pytest.param("strikes", [["aborted", [[0]]]], id="strikes: a core with no value"),
        pytest.param("strikes", [["aborted", [[0, -3]]], ["aborted", [[0, -3]]]], id="strikes: one twice"),
        pytest.param("software", 5, id="software: not a list"),
        pytest.param("software", "aborted", id="software: a text"),
        pytest.param("software", {"aborted": 1}, id="software: an object"),
        pytest.param("software", ["pass"], id="software: an outcome no suspect"),
        pytest.param("software", ["hung", "hung"], id="software: one twice"),
        pytest.param("software", [["hung"]], id="software: an outcome in a list"),
    ],
)
def test_a_strike_or_mark_the_session_could_not_have_written_refuses_the_stored_session_naming_it(name, written):
    raw = json.loads(json.dumps(stored_to_json(stored_with_marks())))
    raw[name] = written
    with pytest.raises(ValueError, match=f"the stored session's {name} is "):
        stored_from_json(raw, continued=False)


@pytest.mark.req("SUSPECT.explorer")
@pytest.mark.parametrize("graded", [Group.SILICON, Group.APPARATUS])
def test_the_world_refuses_a_machine_that_grades_every_suspect_one_way(monkeypatch, graded):
    def one_way(s, spec, rep):
        return s, (graded if rep.group is Group.SUSPECT else rep.group)

    monkeypatch.setattr(session, "_suspected", one_way)
    fake = walker()
    until(fake, proving)
    with pytest.raises(Broken, match="a suspect the world grades "):
        fake.deliver(suspect())
        until(fake, anything)
        fake.deliver(suspect())


@pytest.mark.req("L18.d.4.unstored")
def test_the_world_refuses_a_machine_that_stores_a_test_in_flight_without_opening_its_row(monkeypatch):
    def unopened(st, first=False, parent=None, opens=None):
        return Commit(st, first, parent)

    monkeypatch.setattr(session, "Commit", unopened)
    with pytest.raises(Broken, match="its row was not stored with the state that holds it"):
        until(walker(), proving)


@pytest.mark.req("SUSPECT.explorer")
def test_the_world_refuses_a_machine_that_loses_a_strike_across_a_close(monkeypatch):
    real = session.reconstruct
    monkeypatch.setattr(session, "reconstruct", lambda st: replace(real(st), strikes=()))
    fake = walker()
    until(fake, proving)
    fake.deliver(suspect())
    fake.post(Close())
    fake.new_process()
    fake.post(Resume(1))
    until(fake, anything)
    with pytest.raises(Broken, match="a suspect the world grades silicon moved the session otherwise"):
        fake.deliver(suspect())


@pytest.mark.req("SUSPECT.explorer")
def test_the_world_keeps_only_the_strikes_its_stored_state_kept_when_a_commit_is_lost():
    fake = walker()
    until(fake, proving)
    fake.faults.fail_commits = 1
    fake.deliver(suspect())
    assert fake.state.strikes and fake.db.strikes == ()
    fake.new_process()
    assert fake.struck == Struck()


def suspect_row(core: int, value: int, outcome: str, cells, row: int = 0) -> dict:
    found = single_core_row("search", core, value, "suspect", cells, row=row)
    evidence = {**json.loads(found["evidence_json"]), "suspect": outcome}
    return {**found, "evidence_json": json.dumps(evidence)}


@pytest.mark.req("SUSPECT.split")
@pytest.mark.parametrize(
    ("software", "failed"), [((), -31), (("aborted",), None), (("hung",), -31)], ids=["none", "its own", "another"]
)
def test_the_margin_map_reads_a_suspect_as_a_failure_unless_its_session_marked_its_outcome_software(software, failed):
    cells = [[5400, 55, 20.0]]
    found = margins([single_core_row("search", 9, -30, "pass", cells), suspect_row(9, -31, "aborted", cells)], software)
    cell = found[9]["bins"][5400]
    assert (cell["passed"], cell["failed"]) == (-30, failed)


@pytest.mark.req("SUSPECT.split")
@pytest.mark.parametrize(("software", "limit"), [((), -30), (("aborted",), -31)], ids=["none", "its own"])
def test_the_split_charges_a_suspect_unless_its_session_marked_its_outcome_software(software, limit):
    rows = [
        single_core_row("search", 0, -31, "pass", FAST),
        single_core_row("search", 0, -30, "pass", FAST),
        suspect_row(0, -31, "aborted", FAST, row=5),
    ]
    found = split(rows, replace(completed_session({0: -28}), software=software))
    assert found.limits == ((0, limit),)


@pytest.mark.req("SUSPECT.split")
def test_a_suspect_its_session_marked_software_is_no_pass_in_the_split():
    rows = [single_core_row("search", 0, -30, "pass", FAST), suspect_row(0, -32, "aborted", FAST)]
    found = split(rows, replace(completed_session({0: -28}), software=("aborted",)))
    assert found.limits == ((0, -30),)


@pytest.mark.req("A2.split")
@pytest.mark.parametrize(
    ("row", "limit"),
    [
        pytest.param(single_core_row("live1", 0, -32, "pass", FAST), -32, id="a live1 pass"),
        pytest.param(single_core_row("steady", 0, -32, "pass", FAST), -30, id="an all-core pass"),
        pytest.param(single_core_row("search", 0, -32, None, FAST, ended=False), -30, id="a test that never ended"),
        pytest.param(single_core_row("search", 0, -32, "pass", [[5500, 55, 0.0]]), -30, id="no covered seconds"),
        pytest.param(single_core_row("search", 0, -32, "thermal", FAST), -30, id="a thermal stop"),
    ],
)
def test_a_core_s_limit_is_its_deepest_ended_one_core_pass_with_covered_seconds(row, limit):
    found = split([single_core_row("search", 0, -30, "pass", FAST), row], completed_session({0: -28}))
    assert found.limits == ((0, limit),)


@dataclass
class SuspectFirst(FakeRunner):
    said: bool = False

    def run(self, spec, stop, sink=None) -> Report:
        report = super().run(spec, stop, sink)
        if self.said:
            return report
        self.said = True
        return replace(report, group=Group.SUSPECT, suspect="hung")


@pytest.mark.req("SUSPECT.split")
def test_a_test_row_keeps_the_suspect_its_report_named_and_every_other_row_names_none(tmp_path):
    hardware = FakeHardware()
    r = rig(tmp_path, hardware, SuspectFirst(hardware))
    r.start(config(), 1, 7, True)
    while len(rows(r, "SELECT id FROM tuner_tests WHERE ended_at IS NOT NULL")) < 2:
        r.step(0.01)
    ended = rows(r, "SELECT verdict, evidence_json FROM tuner_tests WHERE ended_at IS NOT NULL ORDER BY id")
    named = [(row["verdict"], json.loads(row["evidence_json"])["suspect"]) for row in ended]
    assert named[0] == ("suspect", "hung")
    assert {suspect for _, suspect in named[1:]} == {""}


@pytest.mark.req("SUSPECT.split")
def test_a_suspect_row_that_names_its_outcome_in_no_text_is_refused_naming_the_test():
    row = suspect_row(9, -31, "aborted", [[5400, 55, 20.0]], row=7)
    broken = {**row, "evidence_json": row["evidence_json"].replace('"aborted"', "5")}
    with pytest.raises(UnreadableEvidenceError, match="test 7 has evidence_json"):
        margins([broken], ())

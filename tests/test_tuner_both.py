from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field, replace

import pytest

from corecycler import cli
from corecycler.tuner import live, live_hw
from corecycler.tuner.live import read_stored, stored_from_json, stored_to_json
from corecycler.tuner.machine.session import BOTH_FROM_PARENT, BOTH_RESTART, QUARANTINE_STREAK, transition
from corecycler.tuner.machine.types import (
    ONE_CORE_STAGES,
    Abort,
    Close,
    Commit,
    ContinueOnSetup,
    CoreRecord,
    DatabaseFailed,
    Group,
    Incident,
    Lifecycle,
    Load,
    Mode,
    PauseReason,
    PauseRequest,
    Phase,
    Report,
    RestartOnSetup,
    RevertAll,
    SessionState,
    Stage,
    Start,
    StartBoth,
    StartWorker,
    Stored,
    ValidateProfile,
    WorkerReported,
    WriteCO,
    WriteShaper,
)
from corecycler.tuner.wording import NO_SHAPER, table_words
from tests._tuner_world import (
    SHAPER,
    SHAPER_SET,
    SHAPER_ZERO,
    Evidence,
    Fake,
    Resume,
    base_of,
    fresh,
    run_to_rest,
    start,
    table,
)
from tests.test_cli import one_core
from tests.test_tuner_live import (
    UNCAPPED,
    CutRunner,
    FakeHardware,
    FakeRunner,
    FakeSmu,
    Killed,
    config,
    database,
    judged_since,
    named_by_the_next_boot,
    rig,
    rows,
    stepped_until,
    warm,
)

SETUP = (("bios", "A"), (SHAPER, SHAPER_ZERO), ("kernel", "K1"))
TABLE = table(-1)
TABLE_WORDS = table_words(TABLE)


def completed_parent(edges: tuple[int, ...] = (-3, -2), **cfg) -> Fake:
    settings = {"max_offset": -5, "k_1t": 1, "k_2t": 1, "wait_between_cores_s": 0.0, "endurance": False, **cfg}
    fake = fresh(len(edges), list(edges), 2, **settings)
    fake.setup = SETUP
    start(fake)
    run_to_rest(fake, 4000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    return fake


def proving(fake: Fake) -> Fake:
    fake.post(StartBoth(1, 2, 7))
    assert fake.state.lifecycle is Lifecycle.RUNNING
    return fake


def values(fake: Fake) -> dict[int, int]:
    return {r.core: r.value for r in fake.state.cores}


def recorded(fake: Fake) -> list:
    effects: list = []
    apply = fake.apply

    def recording(state, effect):
        effects.append(effect)
        return apply(state, effect)

    fake.apply = recording
    return effects


def until(fake: Fake, reached) -> None:
    while not reached(fake):
        assert fake.progress()


def in_a_test(fake: Fake) -> bool:
    return fake.worker is not None


def written_before_the_first_test(effects: list) -> list:
    first = next(index for index, effect in enumerate(effects) if isinstance(effect, StartWorker))
    return [effect for effect in effects[:first] if isinstance(effect, WriteShaper)]


@pytest.mark.req("A2.both.start", "A2.both.session")
def test_a_both_start_from_a_completed_parent_at_shaper_0_writes_the_split_s_co_and_shaper_and_starts_live1():
    fake = completed_parent()
    co = values(fake)
    effects = recorded(fake)
    proving(fake)
    s = fake.state
    assert (s.session_id, s.config, s.flow.stage, s.flow.split_of) == (
        2,
        replace(fake.config, mode=Mode.BOTH),
        Stage.LIVE1,
        1,
    )
    assert (values(fake), s.shaper, s.baseline) == (co, TABLE, tuple((core, 0) for core in co))
    parent = fake.completed[0]
    assert (s.seed, s.base_co, s.power, s.setup) == (7, tuple(co.items()), parent.power, parent.setup)
    assert (s.failed_vectors, s.cleared_vectors) == (parent.failed_vectors, parent.cleared_vectors)
    assert (s.flow.validating, s.flow.allcore.floors) == (tuple(co.items()), tuple(co.items()))
    commit = effects[0]
    assert (isinstance(commit, Commit), commit.first, commit.parent, commit.stored.shaper) == (True, True, 1, TABLE)
    assert [effect for effect in effects if isinstance(effect, WriteShaper)] == [WriteShaper(TABLE)]
    started = f"started: session 2, Both mode on session 1's split: CO 0: {co[0]}, 1: {co[1]}, Curve Shaper"
    assert f"{started} {TABLE_WORDS}" in fake.log
    fake.fire()
    assert (fake.worker.spec.stage, dict(fake.worker.spec.vector)) == (Stage.LIVE1, co)
    assert (fake.co, fake.shaper_now()) == (co, TABLE_WORDS)


@pytest.mark.req("A2.both.start")
def test_a_both_start_sends_the_parent_s_co_to_the_baseline_before_it_writes_the_curve_shaper():
    fake = completed_parent((-3, 0))
    effects = recorded(fake)
    proving(fake)
    written = [effect for effect in effects if isinstance(effect, WriteCO | WriteShaper)]
    assert written[:2] == [WriteCO(0, 0), WriteShaper(TABLE)]


@pytest.mark.req("TERMS.kvw_cache")
def test_a_both_start_writes_the_baseline_only_to_a_core_whose_resident_value_differs_from_it():
    fake = completed_parent((-3, 0))
    assert fake.resident == {0: -3, 1: 0}
    effects = recorded(fake)
    proving(fake)
    assert [effect for effect in effects if isinstance(effect, WriteCO)] == [WriteCO(0, 0)]


@pytest.mark.req("L18.d.4.3h")
def test_a_crash_before_the_first_test_of_a_both_session_is_an_incident_since_no_core_starts_in_test():
    fake = proving(completed_parent())
    split = values(fake)
    fake.crash()
    fake.post(Resume(2))
    s = fake.state
    assert (s.lifecycle, s.incidents, s.resume_streak, values(fake)) == (
        Lifecycle.RUNNING,
        (Incident.CRASH,),
        0,
        split,
    )


@pytest.mark.req("L29.e")
def test_a_late_report_of_a_test_stopped_before_the_both_start_is_dropped_by_its_token():
    fake = completed_parent()
    fake.post(ValidateProfile(1))
    until(fake, in_a_test)
    fake.faults.slow_stops = 1
    fake.post(Abort())
    late, fake.lingering = fake.lingering, None
    proving(fake)
    fake.fire()
    testing = fake.state
    fake.post(WorkerReported(late.token, fake.verdict_for(late.spec)))
    assert (fake.state, fake.worker.token) == (testing, testing.slot.token)


def refusal_world(fake: Fake):
    return replace(fake.world(), bios_co=tuple((core, fake.co.get(core)) for core, _ in fake.layout.cpus_of))


REFUSALS = [
    pytest.param(
        lambda w: replace(w, held_session=(3, "paused")), "Session 3 is paused: Resume or Abort it first.", id="held"
    ),
    pytest.param(lambda w: replace(w, stored=None), "session 1 is not stored", id="not stored"),
    pytest.param(
        lambda w: replace(w, stored=replace(w.stored, session_id=3)),
        "session 1 is not stored",
        id="another session stored",
    ),
    pytest.param(
        lambda w: replace(w, stored=None, stored_unread="session 1 could not be read: KeyError('base_co')"),
        "session 1 could not be read: KeyError('base_co')",
        id="unreadable",
    ),
    pytest.param(
        lambda w: replace(w, stored=replace(w.stored, status="aborted")),
        "session 1 is aborted: a Both session starts only from a completed CO session",
        id="not completed",
    ),
    pytest.param(
        lambda w: replace(w, stored=replace(w.stored, config=replace(w.stored.config, mode=Mode.BOTH))),
        "session 1 is a both session: a Both session starts only from a completed CO session",
        id="not a CO session",
    ),
    pytest.param(
        lambda w: replace(
            w, stored=replace(w.stored, status="aborted", config=replace(w.stored.config, mode=Mode.BOTH))
        ),
        "session 1 is aborted: a Both session starts only from a completed CO session",
        id="not completed before not a CO session",
    ),
    pytest.param(
        lambda w: replace(w, preflight_refusal="another tool holds the heavy-test lock"),
        "another tool holds the heavy-test lock",
        id="the preflight",
    ),
    pytest.param(
        lambda w: replace(w, co_range=None),
        "this CPU's CO range is unknown; start a new session",
        id="the parent's configuration",
    ),
    pytest.param(
        lambda w: replace(w, setup=(("bios", "A"), (SHAPER, NO_SHAPER), ("kernel", "K1"))),
        "this CPU has no Curve Shaper, so there is no Shaper to prove",
        id="no Curve Shaper",
    ),
    pytest.param(
        lambda w: replace(w, setup=(("bios", "A"), ("kernel", "K1"))),
        "this CPU has no Curve Shaper, so there is no Shaper to prove",
        id="no Curve Shaper read",
    ),
    pytest.param(
        lambda w: replace(w, split="core 0 has no single-core pass with covered seconds"),
        "session 1's split is refused: core 0 has no single-core pass with covered seconds",
        id="the split",
    ),
    pytest.param(
        lambda w: replace(
            w,
            setup=(("bios", "A"), (SHAPER, NO_SHAPER), ("kernel", "K1")),
            split="core 0 has no single-core pass with covered seconds",
        ),
        "this CPU has no Curve Shaper, so there is no Shaper to prove",
        id="no Curve Shaper before the split",
    ),
    pytest.param(
        lambda w: replace(w, cpus_of=(*w.cpus_of, (2, (4, 5)))),
        "session 1 did not tune cores [2]: one Curve Shaper write moves every core, so a Both session needs a parent "
        "that tuned them all",
        id="a core the parent left out",
    ),
    pytest.param(
        lambda w: replace(w, bios_co=((0, None), (1, 0))), "the CO of core 0 could not be read", id="the CO unread"
    ),
    pytest.param(
        lambda w: replace(w, setup=(("bios", "A"), (SHAPER, SHAPER_SET), ("kernel", "K1"))),
        "the Curve Shaper is not 0 (Low -3/-2/-1): set it to 0, then start the Both session",
        id="the Shaper not 0",
    ),
    pytest.param(
        lambda w: replace(
            w,
            setup=(("bios", "A"), (SHAPER, SHAPER_SET), ("kernel", "K1")),
            power=(("platform profile", "power-saver"),),
        ),
        "the Curve Shaper is not 0 (Low -3/-2/-1): set it to 0, then start the Both session",
        id="the Shaper not 0 before the power",
    ),
    pytest.param(
        lambda w: replace(w, power=(("platform profile", "power-saver"),)),
        "Power profile balanced to power-saver. Put the power back, then start the Both session.",
        id="the power",
    ),
    pytest.param(
        lambda w: replace(w, setup=(("bios", "B"), (SHAPER, SHAPER_ZERO), ("kernel", "K1"))),
        "BIOS A to B since session 1: a Both session proves the split on the setup it was found on",
        id="the setup",
    ),
    pytest.param(
        lambda w: replace(w, stored_crash_suspects=(0,)),
        "the boot session 1 completed in crashed, while cores 0 held unproven values, and a completed session has no "
        "step that attributes it: start a new session",
        id="a crash after the parent completed",
    ),
    pytest.param(
        lambda w: replace(w, stored_crash_suspects=(0, 1), stored_end_unread="journalctl -b exited 1"),
        "the boot session 1 completed in an end that could not be read (journalctl -b exited 1), treated as a crash, "
        "while cores 0, 1 held unproven values, and a completed session has no step that attributes it: start a new "
        "session",
        id="an unread end after the parent completed",
    ),
]


@pytest.mark.parametrize(("changed", "said"), REFUSALS)
@pytest.mark.req("A2.both.start")
def test_a_both_start_is_refused_by_name_and_touches_nothing(changed, said):
    fake = completed_parent()
    result = transition(SessionState(next_token=9), StartBoth(1, 2, 7), changed(refusal_world(fake)))
    assert (result.refused, result.effects, result.state) == (said, (), SessionState(next_token=9))


@pytest.mark.parametrize("held", [Lifecycle.RUNNING, Lifecycle.PAUSING, Lifecycle.PAUSED])
@pytest.mark.req("A2.both.start")
def test_a_both_start_is_refused_while_this_process_holds_a_session(held):
    fake = proving(completed_parent())
    until(fake, in_a_test)
    if held is not Lifecycle.RUNNING:
        fake.post(PauseRequest())
    if held is Lifecycle.PAUSED:
        fake.deliver()
    assert fake.state.lifecycle is held
    result = transition(fake.state, StartBoth(1, 3, 7), refusal_world(fake))
    assert (result.refused, result.effects, result.state) == (
        "a session is held: pause or abort it first",
        (),
        fake.state,
    )


@pytest.mark.req("A2.both.start")
def test_a_both_session_starts_only_from_a_parent_it_names_and_never_from_a_configuration():
    fake = completed_parent()
    asked, world = Start(replace(fake.config, mode=Mode.BOTH), 2, 7, True), refusal_world(fake)
    result = transition(SessionState(), asked, world)
    assert (result.refused, result.effects) == (BOTH_FROM_PARENT, ())
    held = transition(SessionState(), asked, replace(world, held_session=(3, "paused")))
    assert (held.refused, held.effects) == ("Session 3 is paused: Resume or Abort it first.", ())


def a_dead_boot(fake: Fake) -> object:
    until(fake, in_a_test)
    fake.crash()
    assert fake.shaper_now() == SHAPER_ZERO
    return Resume(2)


def paused(fake: Fake) -> None:
    until(fake, in_a_test)
    fake.post(PauseRequest())
    fake.deliver()
    assert (fake.state.pause.reason, fake.shaper_now()) == (PauseReason.USER, SHAPER_ZERO)


def a_pause(fake: Fake) -> object:
    paused(fake)
    return Resume(2)


def a_new_kernel(fake: Fake) -> object:
    until(fake, in_a_test)
    fake.reboot()
    fake.setup = (*SETUP[:2], ("kernel", "K2"))
    return Resume(2, child_id=3)


def its_completion(fake: Fake) -> object:
    run_to_rest(fake, 4000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    return ValidateProfile(2)


@pytest.mark.parametrize(
    ("after", "session"),
    [(a_dead_boot, 2), (a_pause, 2), (a_new_kernel, 3), (its_completion, 2)],
    ids=["resume after a dead boot", "resume after a pause", "continue onto a new kernel", "validate"],
)
@pytest.mark.req("A2.both.write")
def test_the_table_is_written_before_the_first_test_of_every_resume_continue_or_validate(after, session):
    fake = proving(completed_parent())
    entry = after(fake)
    effects = recorded(fake)
    fake.post(entry)
    until(fake, in_a_test)
    assert written_before_the_first_test(effects) == [WriteShaper(TABLE)]
    assert (fake.state.session_id, fake.shaper_now()) == (session, TABLE_WORDS)


@pytest.mark.req("A2.both.write")
def test_a_refused_shaper_write_pauses_as_an_smu_write_naming_the_shaper_with_every_core_and_the_shaper_at_base():
    fake = completed_parent()
    fake.co = dict.fromkeys(fake.co, 0)
    fake.resident = dict.fromkeys(fake.resident, 0)
    fake.faults.refuse_writes = 1
    fake.post(StartBoth(1, 2, 7))
    pause = fake.state.pause
    assert (fake.state.lifecycle, pause.reason) == (Lifecycle.PAUSED, PauseReason.SMU_WRITE)
    assert pause.detail == f"the Curve Shaper refused {TABLE_WORDS}: injected refusal"
    assert (fake.db.status, fake.shaper_now(), set(fake.co.values())) == ("paused", SHAPER_ZERO, {0})


def another_tool_writes(shaper: str):
    def writes(fake: Fake) -> None:
        fake.setup = tuple((name, shaper if name == SHAPER else value) for name, value in fake.setup)
        fake.shaper_written = None

    return writes


@pytest.mark.parametrize("asked", [False, True], ids=["running", "a pause asked for"])
@pytest.mark.parametrize("shaper", [SHAPER_SET, SHAPER_ZERO], ids=["another table", "the base"])
@pytest.mark.req("A2.both.setup")
def test_a_shaper_read_other_than_its_table_while_it_runs_pauses_naming_the_shaper_moved_by_another_tool(shaper, asked):
    fake = proving(completed_parent())
    until(fake, in_a_test)
    if asked:
        fake.post(PauseRequest())
    assert fake.state.lifecycle is (Lifecycle.PAUSING if asked else Lifecycle.RUNNING)
    another_tool_writes(shaper)(fake)
    fake.deliver()
    pause = fake.state.pause
    assert (pause.reason, pause.detail) == (
        PauseReason.SETUP_CHANGED,
        "Curve Shaper moved by another tool. Put it back and Resume, or Continue.",
    )
    assert fake.shaper_now() == SHAPER_ZERO


@pytest.mark.parametrize(
    ("written", "pause"),
    [
        pytest.param(TABLE, None, id="its own table"),
        pytest.param(table(-3), "Curve Shaper. Put it back and Resume, or Continue.", id="another table"),
    ],
)
@pytest.mark.req("A2.both.setup")
def test_a_resume_takes_a_read_of_its_own_table_before_its_write_as_its_base_and_pauses_on_any_other(written, pause):
    fake = proving(completed_parent())
    paused(fake)
    fake.shaper_written, fake.shaper_outside = written, True
    fake.post(Resume(2))
    assert (fake.state.pause.detail if fake.state.pause else None) == pause


@pytest.mark.req("A2.both.left")
def test_the_fake_world_keeps_a_table_another_tool_wrote_through_a_pause_and_writes_0_over_it_at_an_abort():
    fake = proving(completed_parent())
    paused(fake)
    other = table(-3)
    fake.shaper_written, fake.shaper_outside = other, True
    fake.post(Resume(2))
    assert (fake.state.lifecycle, fake.shaper_now(), fake.shaper_outside) == (
        Lifecycle.PAUSED,
        table_words(other),
        True,
    )
    fake.post(Abort())
    assert (fake.state.lifecycle, fake.shaper_now(), fake.shaper_outside) == (Lifecycle.ABORTED, SHAPER_ZERO, False)


def refusing_the_next_shaper_write(fake: Fake) -> None:
    apply = fake.apply

    def refusing(state, effect):
        if isinstance(effect, WriteShaper):
            fake.faults.refuse_writes = 1
            fake.apply = apply
        return apply(state, effect)

    fake.apply = refusing


@pytest.mark.req("A2.both.left")
def test_the_fake_world_sends_the_shaper_back_after_a_refused_continue_over_another_tool_s_table():
    fake = proving(completed_parent())
    paused(fake)
    fake.shaper_written, fake.shaper_outside = table(-3), True
    fake.post(Resume(2))
    refusing_the_next_shaper_write(fake)
    fake.post(ContinueOnSetup(3))
    assert (fake.state.session_id, fake.state.pause.reason) == (3, PauseReason.SMU_WRITE)
    assert (fake.shaper_now(), fake.shaper_outside) == (SHAPER_ZERO, False)


@pytest.mark.req("A2.both.left", "A2.both.start")
def test_a_continue_whose_co_write_is_refused_never_reached_the_shaper_and_leaves_another_tool_s_table():
    fake = proving(completed_parent())
    paused(fake)
    fake.shaper_written, fake.shaper_outside = table(-3), True
    fake.post(Resume(2))
    fake.faults.refuse_writes = 1
    fake.post(ContinueOnSetup(3))
    assert (fake.state.session_id, fake.state.pause.reason) == (3, PauseReason.SMU_WRITE)
    assert (fake.shaper_now(), fake.shaper_outside) == (table_words(table(-3)), True)


@pytest.mark.req("A2.both.setup")
def test_a_driver_killed_in_this_boot_with_its_table_in_place_resumes_without_a_pause():
    fake = proving(completed_parent())
    until(fake, in_a_test)
    fake.new_process()
    assert fake.shaper_now() == TABLE_WORDS
    fake.post(Resume(2))
    assert (fake.state.lifecycle, fake.state.pause) == (Lifecycle.RUNNING, None)
    run_to_rest(fake, 4000)
    assert (fake.state.lifecycle, fake.shaper_now()) == (Lifecycle.COMPLETED, TABLE_WORDS)


def paused_on_a_new_bios(fake: Fake) -> None:
    until(fake, in_a_test)
    fake.crash()
    fake.setup = (("bios", "B"), *SETUP[1:])
    fake.post(Resume(2))
    assert fake.state.pause.detail == "BIOS A to B. Put it back and Resume, or Continue."
    fake.shaper_written, fake.shaper_outside = TABLE, True


@pytest.mark.req("A2.both.setup")
def test_a_continue_records_a_read_of_its_own_table_as_its_base():
    fake = proving(completed_parent())
    paused_on_a_new_bios(fake)
    fake.post(ContinueOnSetup(3))
    assert (fake.state.session_id, fake.state.lifecycle) == (3, Lifecycle.RUNNING)
    assert dict(fake.db.setup)[SHAPER] == SHAPER_ZERO


@pytest.mark.req("A2.both.setup")
def test_a_read_of_its_own_table_is_no_setup_change_to_continue_on():
    fake = proving(completed_parent())
    paused_on_a_new_bios(fake)
    fake.setup = SETUP
    assert fake.post(ContinueOnSetup(3)) == "Nothing changed: Resume."


@pytest.mark.req("A2.both.setup")
def test_a_both_session_cannot_restart_on_a_new_setup_and_is_told_the_way_on():
    fake = proving(completed_parent())
    assert "paused as setup_changed" in fake.post(RestartOnSetup(3, acknowledged=True))
    paused_on_a_new_bios(fake)
    assert fake.post(RestartOnSetup(3, acknowledged=True)) == BOTH_RESTART
    assert (fake.state.session_id, fake.state.pause.reason) == (2, PauseReason.SETUP_CHANGED)


@pytest.mark.req("A2.both.base")
def test_quarantine_sends_a_table_the_bios_put_back_to_0_with_the_cores():
    fake = proving(completed_parent((-6, -6), max_offset=-8))
    fake.setup = tuple((name, TABLE_WORDS if name == SHAPER else value) for name, value in fake.setup)
    effects = recorded(fake)
    for _ in range(QUARANTINE_STREAK):
        until(fake, in_a_test)
        fake.crash(evidence=(Evidence(fake.worker.spec.core, False),))
        assert fake.shaper_now() == TABLE_WORDS
        fake.post(Resume(2))
    revert = next(effect for effect in effects if isinstance(effect, RevertAll))
    assert (fake.state.lifecycle, revert.shaper) == (Lifecycle.QUARANTINED, base_of(TABLE))
    assert (fake.shaper_now(), set(fake.co.values())) == (SHAPER_ZERO, {0})


@pytest.mark.parametrize("ending", ["abort", "pause", "close", "database"])
@pytest.mark.req("A2.both.base")
def test_every_path_that_sends_the_cores_back_to_their_baseline_writes_the_base_shaper(ending):
    fake = proving(completed_parent())
    until(fake, in_a_test)
    effects = recorded(fake)
    if ending == "abort":
        fake.post(Abort())
    elif ending == "pause":
        fake.post(PauseRequest())
        fake.deliver()
    elif ending == "close":
        fake.post(Close())
    else:
        fake.faults.fail_commits = 1
        fake.deliver()
    revert = next(effect for effect in effects if isinstance(effect, RevertAll))
    stock = tuple((core, 0) for core, _ in fake.layout.cpus_of)
    assert (revert.values, revert.shaper) == (stock, base_of(TABLE))
    assert (fake.shaper_now(), set(fake.co.values())) == (SHAPER_ZERO, {0})


@pytest.mark.req("A2.both.base")
def test_an_abort_ends_a_both_session_aborted_even_at_the_split_s_values_and_names_the_shaper():
    fake = proving(completed_parent())
    until(fake, in_a_test)
    assert values(fake) == dict(fake.state.flow.validating)
    fake.post(Abort())
    assert (fake.state.lifecycle, fake.db.status) == (Lifecycle.ABORTED, "aborted")
    assert fake.log[-1] == (
        "aborted: aborted on request; every owned core is sent back to its baseline and the Curve Shaper to 0"
    )


def in_finalize(fake: Fake) -> bool:
    flow = fake.state.flow
    return flow is not None and flow.stage is Stage.FINALIZE and flow.applied


@pytest.mark.req("A2.both.finalize")
def test_finalize_reads_the_shaper_back_and_pauses_on_a_mismatch():
    fake = proving(completed_parent())
    until(fake, in_finalize)
    another_tool_writes(SHAPER_SET)(fake)
    fake.fire()
    pause = fake.state.pause
    assert (fake.state.lifecycle, pause.reason) == (Lifecycle.PAUSED, PauseReason.SETUP_CHANGED)
    assert pause.detail.startswith("Curve Shaper moved by another tool.")


@pytest.mark.req("A2.both.result")
def test_a_completed_both_session_keeps_its_table_in_place_and_names_it():
    fake = proving(completed_parent())
    run_to_rest(fake, 4000)
    assert (fake.state.lifecycle, fake.db.status, fake.db.shaper) == (Lifecycle.COMPLETED, "completed", TABLE)
    assert (fake.shaper_now(), fake.co) == (TABLE_WORDS, values(fake))
    finals = ", ".join(f"{core}: {value}" for core, value in values(fake).items())
    assert f"completed: final values {finals}; Curve Shaper {TABLE_WORDS}" in fake.log


def ran_at_its_values(fake: Fake) -> list[tuple[Stage, str | None, bool]]:
    """Every all-core test the session delivers until it rests, and whether its table and its values were on then."""
    ran = []
    while fake.progress():
        if fake.worker is not None and fake.worker.spec.stage not in ONE_CORE_STAGES:
            spec = fake.worker.spec
            on = fake.shaper_now() == TABLE_WORDS and fake.co == dict(spec.vector) == values(fake)
            ran.append((spec.stage, spec.load.value, on))
    return ran


@pytest.mark.req("A2.both.flow")
def test_a_both_session_runs_the_hot_load_and_a_whole_transient_window_at_its_co_and_table_together():
    fake = proving(a_split_that_holds())
    ran = ran_at_its_values(fake)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert ran[:2] == [(Stage.STEADY, "hot", True), (Stage.TRANSIENT, "burst", True)]
    window = [load for stage, load, _ in ran if stage is Stage.TRANSIENT]
    seconds = dict(fake.state.config.stage_seconds)
    assert sum(seconds[load] for load in window) >= fake.state.config.transient_window_s
    assert Stage.TIGHTEN not in {stage for stage, _, _ in ran}
    assert all(on for _, _, on in ran)


@pytest.mark.req("A2.both.flow")
@pytest.mark.parametrize("load", ["hot", "transient"])
def test_a_both_session_backs_a_core_off_that_fails_an_all_core_load_only_with_its_table(load):
    fake = proving(a_split_that_holds())
    before = values(fake)
    setattr(fake, f"edges_{load}", {core: value + 1 for core, value in before.items()})
    run_to_rest(fake, 4000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert values(fake) == {core: value + 1 for core, value in before.items()}
    assert fake.shaper_now() == TABLE_WORDS


@pytest.mark.req("A2.both.flow")
def test_a_validation_of_a_co_session_runs_no_hot_and_no_transient_stage():
    fake = completed_parent()
    fake.post(ValidateProfile(1))
    stages = set()
    while fake.progress():
        if fake.worker is not None:
            stages.add(fake.worker.spec.stage)
    assert (fake.state.lifecycle, stages) == (Lifecycle.COMPLETED, {Stage.LIVE1, Stage.MEMORY, Stage.SOAK})


@pytest.mark.req("A2.both.result")
def test_an_aborted_validation_of_a_completed_both_session_leaves_it_completed_with_its_table():
    fake = proving(completed_parent())
    run_to_rest(fake, 4000)
    fake.post(ValidateProfile(2))
    until(fake, in_a_test)
    fake.post(PauseRequest())
    fake.deliver()
    assert fake.shaper_now() == SHAPER_ZERO
    fake.post(Abort())
    assert (fake.db.status, fake.shaper_now(), fake.co) == ("completed", TABLE_WORDS, values(fake))
    assert fake.log[-1] == (
        "completed: validation aborted; the session stays completed and its values and its Curve Shaper are sent back"
    )


def its_kernel_moved_after_a_reboot(fake: Fake) -> None:
    fake.reboot()
    fake.setup = (*SETUP[:2], ("kernel", "K2"))
    fake.post(ValidateProfile(2))
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED


def its_power_moved_while_it_ran(fake: Fake) -> None:
    fake.post(ValidateProfile(2))
    until(fake, in_a_test)
    assert fake.shaper_now() == TABLE_WORDS
    fake.power = (("platform profile", "power-saver"),)


@pytest.mark.req("L30.e.moved", "A2.both.result")
@pytest.mark.parametrize(
    ("moved", "said"),
    [(its_kernel_moved_after_a_reboot, "kernel K1 to K2"), (its_power_moved_while_it_ran, "power-saver")],
    ids=["the kernel moved", "the power moved"],
)
def test_an_aborted_validation_of_a_completed_both_session_on_a_moved_setup_sends_the_cores_and_the_shaper_to_base(
    moved, said
):
    fake = proving(completed_parent())
    run_to_rest(fake, 4000)
    finals = values(fake)
    moved(fake)
    fake.post(Abort())
    assert (fake.db.status, fake.shaper_now(), fake.co) == ("completed", SHAPER_ZERO, fake.bios)
    assert {r.core: r.value for r in fake.db.cores} == finals
    assert fake.log[-1].startswith(
        "completed: validation aborted; the session stays completed and its values stay off the cores and the Curve"
        " Shaper at 0, since "
    )
    assert said in fake.log[-1]


def stages_started(fake: Fake) -> list:
    effects = recorded(fake)
    run_to_rest(fake, 4000)
    return [effect.spec.stage for effect in effects if isinstance(effect, StartWorker)]


@pytest.mark.req("A2.both.flow", "A2.both.fixed")
def test_a_failure_naming_one_core_moves_that_core_s_co_one_step_and_never_the_shaper():
    fake = completed_parent()
    parent = values(fake)
    bounds = {r.core: r.fb for r in fake.state.cores}
    fake.edges[1] = parent[1] + TABLE[-1][1][1]
    proving(fake)
    effects = recorded(fake)
    run_to_rest(fake, 4000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert values(fake) == {0: parent[0] + 1, 1: parent[1]}
    assert (fake.state.core(0).fb, fake.state.core(1).fb) == (parent[0], bounds[1])
    assert {effect.bands for effect in effects if isinstance(effect, WriteShaper)} <= {TABLE}
    assert {effect.shaper for effect in effects if isinstance(effect, RevertAll)} <= {TABLE, base_of(TABLE)}


@pytest.mark.req("A2.both.flow")
def test_a_both_session_runs_every_stage_but_the_search_and_the_reclaim():
    together = {Stage.LIVE1, Stage.STEADY, Stage.TRANSIENT, Stage.MEMORY, Stage.SOAK}
    fake = proving(completed_parent())
    assert set(stages_started(fake)) == together
    fake = proving(completed_parent(endurance=True, endurance_window_s=2.0))
    assert set(stages_started(fake)) == together | {Stage.ENDURANCE}


def a_split_that_holds() -> Fake:
    """A parent whose cores hold one count deeper alone than all together, so its CO and table pass as they are."""
    fake = completed_parent()
    fake.edges_hot = fake.edges_transient = fake.edges
    fake.edges = {core: edge - 1 for core, edge in fake.edges.items()}
    return fake


def in_the_second_transient_load(fake: Fake) -> bool:
    spec = None if fake.worker is None else fake.worker.spec
    return spec is not None and spec.stage is Stage.TRANSIENT and fake.state.flow.allcore.t_idx == 1


@pytest.mark.req("A2.both.flow", "ALLCORE.continue")
def test_a_both_session_continued_onto_a_new_kernel_in_its_transient_window_starts_the_window_over():
    fake = proving(a_split_that_holds())
    until(fake, in_the_second_transient_load)
    fake.reboot()
    fake.setup = (*SETUP[:2], ("kernel", "K2"))
    fake.post(Resume(2))
    fake.post(ContinueOnSetup(3))
    flow = fake.state.flow
    assert (flow.stage, flow.allcore.t_idx, flow.allcore.t_clean, flow.allcore.tightened) == (
        Stage.STEADY,
        0,
        0.0,
        True,
    )
    assert flow.validating == tuple(values(fake).items())
    seen = set(stages_started(fake))
    assert (fake.state.lifecycle, Stage.TIGHTEN in seen) == (Lifecycle.COMPLETED, False)


@pytest.mark.req("L30.e.stored", "A2.both.flow")
@pytest.mark.parametrize("stage", [Stage.STEADY, Stage.TRANSIENT])
def test_an_all_core_failure_at_a_both_session_s_values_stays_owed_in_the_stored_session(stage):
    fake = proving(a_split_that_holds())
    until(fake, lambda f: f.worker is not None and f.worker.spec.stage is stage)
    fake.deliver(replace(fake.verdict_for(fake.worker.spec), group=Group.SILICON))
    assert stage in fake.db.flow.unreplayed
    stored = json.loads(json.dumps(stored_to_json(fake.db)))
    assert stored_from_json(stored, continued=False).flow.unreplayed == fake.db.flow.unreplayed
    stored["config"]["mode"] = "co"
    with pytest.raises(ValueError, match=f"a validation replays only live1, memory, soak, not {stage}"):
        stored_from_json(stored, continued=False)


@pytest.mark.req("A2.both.session")
def test_the_table_and_the_split_it_proves_survive_the_session_file_and_an_older_file_has_neither():
    fake = proving(completed_parent())
    until(fake, in_a_test)
    st = fake.db
    assert stored_from_json(json.loads(json.dumps(stored_to_json(st))), continued=False) == st
    older = stored_to_json(st)
    del older["shaper"], older["flow"]["split_of"]
    read = stored_from_json(older, continued=False)
    assert (read.shaper, read.flow.split_of) == ((), None)


@dataclass
class ShaperHardware(FakeHardware):
    shaper: tuple | None = None
    written: list = field(default_factory=list)
    refuse_shaper: int = 0
    shaper_reads: str | None = None
    sent_back: list = field(default_factory=list)

    def setup(self, cpus_of, domain_of):
        now = SHAPER_ZERO if self.shaper is None else table_words(self.shaper)
        return (("bios", "A"), (SHAPER, self.shaper_reads or now))

    def write_shaper(self, bands):
        self.written.append(bands)
        if self.refuse_shaper:
            self.refuse_shaper -= 1
            return "refused for the test"
        self.shaper = bands
        return None

    def put_back_shaper(self, bands):
        self.sent_back.append(bands)
        return ShaperHardware.write_shaper(self, bands)


PARENT_CO = {0: -4, 1: -1, 8: -2}
RIG_TABLE = table(-2)


def stored_parent(db, tmp_path) -> Stored:
    parent = Stored(
        session_id=1,
        status="completed",
        config=config(),
        seed=7,
        baseline=tuple((core, 0) for core in PARENT_CO),
        cores=tuple(CoreRecord(core, phase=Phase.PROVEN, value=value) for core, value in PARENT_CO.items()),
        flow=None,
        power=UNCAPPED.named(),
        setup=(("bios", "A"), (SHAPER, SHAPER_ZERO)),
    )
    live.Store(db, tmp_path / "state", live.Identity("bios-1", "cpu-1", None)).save(parent, "boot-a")
    for core, value in ((0, -6), (1, -4), (8, -5)):
        one_core(db, 1, core, value, "pass")
    return parent


def both_rig(tmp_path, hardware: ShaperHardware | None = None):
    db = database(":memory:")
    stored_parent(db, tmp_path)
    hardware = hardware or ShaperHardware()
    return rig(tmp_path, hardware, FakeRunner(hardware), db=db), db


DEEP = {0: -20, 1: -20, 8: -20}


def co_at_each_table_write(hardware) -> list[dict[int, int]]:
    seen = []
    write = hardware.write_shaper

    def noting(bands):
        if any(any(points) for _, points in bands):
            seen.append(dict(hardware.co))
        return write(bands)

    hardware.write_shaper = noting
    return seen


class AnotherBios(ShaperHardware):
    def setup(self, cpus_of, domain_of):
        return (("bios", "B"), *super().setup(cpus_of, domain_of)[1:])


@pytest.mark.req("A2.both.start")
@pytest.mark.parametrize("taken_up_by", ["a resume", "a validation", "a continue"])
def test_a_both_session_taken_up_again_sends_the_co_to_the_baseline_before_it_writes_the_curve_shaper(
    tmp_path, taken_up_by
):
    r, db = both_rig(tmp_path)
    r.start_both(1, 2, 7)
    if taken_up_by == "a validation":
        assert r.run_until_rest(0.01).lifecycle is Lifecycle.COMPLETED
    held = dict.fromkeys(DEEP, 0) if taken_up_by == "a continue" else dict(DEEP)
    after = (AnotherBios if taken_up_by == "a continue" else ShaperHardware)(boot="boot-b", clean=True, co=held)
    again = rig(tmp_path, after, FakeRunner(after), db=db)
    if taken_up_by == "a continue":
        again.resume(2)
        assert again.state.lifecycle is Lifecycle.PAUSED
        after.co[0] = -20
    seen = co_at_each_table_write(after)
    if taken_up_by == "a resume":
        again.resume(2)
    elif taken_up_by == "a validation":
        again.validate(2, acknowledged=True)
    else:
        again.continue_on_setup(acknowledged=True)
    assert again.state.lifecycle is Lifecycle.RUNNING
    assert seen == [dict.fromkeys(DEEP, 0)]


@pytest.mark.req("L18.d.4.1")
@pytest.mark.parametrize("dies_in", ["write_co", "write_shaper"])
def test_a_crash_in_the_first_writes_of_a_continued_both_session_is_counted(tmp_path, monkeypatch, dies_in):
    r, db = both_rig(tmp_path)
    r.start_both(1, 2, 7)
    hardware = AnotherBios(boot="boot-b", clean=True)
    b = rig(tmp_path, hardware, FakeRunner(hardware), db=db)
    b.resume(2)
    assert b.state.pause.reason is PauseReason.SETUP_CHANGED

    def die(*_):
        raise Killed

    monkeypatch.setattr(hardware, dies_in, die)
    with pytest.raises(Killed):
        b.continue_on_setup(acknowledged=True)
    assert b.store.held_session() == (3, "running")
    after = AnotherBios(boot="boot-c")
    c = rig(tmp_path, after, FakeRunner(after), db=db)
    c.resume(3)
    assert c.state.incidents == (Incident.CRASH,)


@pytest.mark.req("L18.d.4.death")
@pytest.mark.parametrize("parent_wrote_in_that_boot", [True, False])
def test_a_core_named_after_a_both_start_died_at_its_first_write_fails_only_a_value_the_tool_confirmed_in_that_boot(
    tmp_path, monkeypatch, parent_wrote_in_that_boot
):
    hardware = ShaperHardware(co=dict(PARENT_CO))
    r, db = both_rig(tmp_path, hardware)
    if parent_wrote_in_that_boot:
        for at, (core, value) in enumerate(PARENT_CO.items(), start=1):
            db.journal_confirm(db.journal_co_intent(1, core, value, True, boot_id=hardware.boot, mono_ns=at))

    def die(*_):
        raise Killed

    monkeypatch.setattr(hardware, "write_co", die)
    with pytest.raises(Killed):
        r.start_both(1, 2, 7)
    after = ShaperHardware(boot="boot-z", co=dict(PARENT_CO), records=named_by_the_next_boot(0))
    again = rig(tmp_path, after, FakeRunner(after), db=db)
    before = rows(again, "SELECT MAX(id) AS id FROM tuner_events")[0]["id"] or 0
    again.resume(2)
    failed, paused_on = again.state.core(0).fb, again.state.pause
    if parent_wrote_in_that_boot:
        assert (failed, paused_on) == (PARENT_CO[0], None)
        assert judged_since(again, before) == [f"core 0 at {PARENT_CO[0]}, last boot crashed, now at -1"]
    else:
        assert (failed, judged_since(again, before)) == (None, [])
        assert (paused_on.reason, paused_on.detail) == (
            PauseReason.HELD_KNOB,
            "core 0 crashed the machine at a value this session does not own",
        )


@pytest.mark.req("A2.both.session", "A2.both.result")
def test_the_rig_starts_a_both_session_linked_to_its_parent_and_completes_with_the_table_in_place(tmp_path, capsys):
    r, db = both_rig(tmp_path)
    r.start_both(1, 2, 7)
    record = next(s for s in db.list_machine_sessions() if s.id == 2)
    assert (record.parent_session_id, record.origin) == (1, "both")
    st, _ = read_stored(db, 2)
    assert (st.config, st.shaper, {c.core: c.value for c in st.cores}) == (
        replace(config(), mode=Mode.BOTH),
        RIG_TABLE,
        PARENT_CO,
    )
    assert r.hardware.written == [RIG_TABLE]
    final = r.run_until_rest(0.01)
    assert (final.lifecycle, r.hardware.shaper, r.hardware.co) == (Lifecycle.COMPLETED, RIG_TABLE, PARENT_CO)
    assert cli.cmd_status(db) == cli.EXIT_COMPLETED
    line = next(line for line in capsys.readouterr().out.splitlines() if line.split()[0] == "2")
    assert "both of 1" in line
    assert line.endswith(f"final values 0: -4, 1: -1, 8: -2; Curve Shaper {table_words(RIG_TABLE)}")


@pytest.mark.req("A2.both.setup")
def test_the_rig_reads_the_setup_again_after_it_writes_the_shaper(tmp_path):
    r, _ = both_rig(tmp_path)
    assert dict(r.setup)[SHAPER] == SHAPER_ZERO
    r.start_both(1, 2, 7)
    assert dict(r.setup)[SHAPER] == table_words(RIG_TABLE)


@pytest.mark.req("L18.d.3.charged")
def test_a_both_start_stores_its_read_of_every_core_s_co_for_the_crash_reading_of_its_boot(tmp_path):
    r, _ = both_rig(tmp_path, ShaperHardware(co=dict(PARENT_CO)))
    r.start_both(1, 2, 7)
    assert rows(r, "SELECT session_id, core_id, value FROM tuner_co_reads ORDER BY id") == [
        {"session_id": 2, "core_id": core, "value": value} for core, value in PARENT_CO.items()
    ]


@pytest.mark.req("A2.both.write")
def test_the_rig_pauses_on_a_refused_shaper_write_and_says_a_shaper_it_could_not_put_back(tmp_path):
    hardware = ShaperHardware(refuse_shaper=2)
    r, _ = both_rig(tmp_path, hardware)
    said = []
    r.say = said.append
    r.start_both(1, 2, 7)
    assert (r.state.lifecycle, r.state.pause.reason) == (Lifecycle.PAUSED, PauseReason.SMU_WRITE)
    assert r.state.pause.detail == f"the Curve Shaper refused {table_words(RIG_TABLE)}: refused for the test"
    assert hardware.written == [RIG_TABLE, base_of(RIG_TABLE)]
    assert hardware.sent_back == [base_of(RIG_TABLE)]
    assert (
        f"revert_failed: the Curve Shaper could not be written back to {SHAPER_ZERO} (refused for the test); its "
        "bands are unknown"
    ) in said


@dataclass
class LandsOtherwise(ShaperHardware):
    lands: tuple | None = None

    def write_shaper(self, bands):
        landed, self.lands = self.lands or bands, None
        problem = super().write_shaper(landed)
        self.written[-1] = bands
        return problem or (None if landed == bands else f"the read-back gave {landed}")


@pytest.mark.req("A2.both.write", "A2.both.left")
def test_a_table_the_cpu_stored_otherwise_is_the_tuner_s_own_and_is_written_back(tmp_path):
    hardware = LandsOtherwise(lands=table(-1))
    r, _ = both_rig(tmp_path, hardware)
    r.start_both(1, 2, 7)
    assert (r.state.lifecycle, r.state.pause.reason) == (Lifecycle.PAUSED, PauseReason.SMU_WRITE)
    assert (hardware.written, hardware.shaper) == ([RIG_TABLE, base_of(RIG_TABLE)], base_of(RIG_TABLE))
    assert rows(r, "SELECT id FROM tuner_events WHERE severity='shaper_left'") == []
    r.resume(2)
    assert (r.state.lifecycle, hardware.shaper) == (Lifecycle.RUNNING, RIG_TABLE)
    hardware.shaper = OTHER_TABLE
    r.signals.append(PauseRequest())
    r.run_until_rest(0.01)
    assert hardware.shaper == OTHER_TABLE
    assert len(rows(r, "SELECT id FROM tuner_events WHERE severity='shaper_left'")) == 1


@pytest.mark.req("A2.both.left")
def test_a_refused_continue_over_another_program_s_table_sends_the_shaper_back(tmp_path):
    hardware = ShaperHardware()
    r, _ = both_rig(tmp_path, hardware)
    r.start_both(1, 2, 7)
    hardware.shaper = OTHER_TABLE
    r.run_until_rest(0.01)
    r.resume(2)
    assert (r.state.pause.reason, hardware.shaper) == (PauseReason.SETUP_CHANGED, OTHER_TABLE)
    hardware.refuse_shaper = 1
    r.continue_on_setup(acknowledged=False)
    assert (r.state.pause.reason, hardware.shaper) == (PauseReason.SMU_WRITE, base_of(RIG_TABLE))


PUT_BACK = RevertAll((), journal=True, shaper=base_of(RIG_TABLE))


@pytest.mark.req("A2.both.left")
def test_a_shaper_the_tuner_could_not_put_back_is_written_again_at_the_next_revert(tmp_path):
    hardware = ShaperHardware()
    r, _ = both_rig(tmp_path, hardware)
    r.start_both(1, 2, 7)
    hardware.refuse_shaper = 1
    r._apply(r.state, PUT_BACK)
    hardware.shaper = table(-1)
    r._apply(r.state, PUT_BACK)
    assert hardware.shaper == base_of(RIG_TABLE)


@pytest.mark.req("A2.both.left")
@pytest.mark.parametrize("settled", [WriteShaper(RIG_TABLE), PUT_BACK], ids=["its table", "0"])
def test_a_shaper_written_after_a_refused_put_back_is_left_when_another_program_writes_it(tmp_path, settled):
    hardware = ShaperHardware()
    r, _ = both_rig(tmp_path, hardware)
    r.start_both(1, 2, 7)
    hardware.refuse_shaper = 1
    r._apply(r.state, PUT_BACK)
    r._apply(r.state, settled)
    hardware.shaper = OTHER_TABLE
    r._apply(r.state, PUT_BACK)
    assert hardware.shaper == OTHER_TABLE


@pytest.mark.req("A2.both.base")
def test_the_rig_sends_a_co_session_back_without_writing_the_curve_shaper(tmp_path):
    hardware = ShaperHardware()
    r = rig(tmp_path, hardware, FakeRunner(hardware))
    r.start(config(), 1, 7, True)
    r.signals.append(Abort())
    assert r.run_until_rest(0.01).lifecycle is Lifecycle.ABORTED
    assert hardware.written == []


@pytest.mark.req("A2.both.base")
@pytest.mark.parametrize(("shaper", "written"), [((), []), (TABLE, [TABLE])], ids=["no table", "a table"])
def test_a_revert_writes_the_curve_shaper_back_only_when_it_names_a_table(tmp_path, shaper, written):
    hardware = ShaperHardware()
    r = rig(tmp_path, hardware, FakeRunner(hardware))
    r._apply(r.state, RevertAll(((0, 0),), journal=False, shaper=shaper))
    assert hardware.written == written


FOREIGN_TABLE = table(-7)
FOREIGN_SAID = (
    f"shaper_left: the Curve Shaper reads {table_words(FOREIGN_TABLE)}, not the {table_words(RIG_TABLE)} the tuner "
    f"wrote: {live.SHAPER_LEFT}"
)


def reverted_over(tmp_path, *, asked=False, **reads):
    hardware = ShaperHardware()
    r, _ = both_rig(tmp_path, hardware)
    said = []
    r.say = said.append
    r.start_both(1, 2, 7)
    for name, value in reads.items():
        setattr(hardware, name, value)
    del hardware.written[:], said[:]
    r._apply(r.state, RevertAll((), journal=True, asked=asked, shaper=base_of(RIG_TABLE)))
    return r, hardware, said


@pytest.mark.req("A2.both.left")
def test_a_revert_the_tuner_issues_leaves_a_curve_shaper_another_program_wrote_and_records_it(tmp_path):
    r, hardware, said = reverted_over(tmp_path, shaper=FOREIGN_TABLE)
    assert (hardware.written, hardware.shaper) == ([], FOREIGN_TABLE)
    assert dict(r.setup)[SHAPER] == table_words(FOREIGN_TABLE)
    assert said == [FOREIGN_SAID]
    assert rows(r, "SELECT message FROM tuner_events WHERE session_id=2 AND severity='shaper_left'") == [
        {"message": FOREIGN_SAID.partition(": ")[2]}
    ]


@pytest.mark.req("A2.both.left")
def test_a_curve_shaper_left_as_it_is_that_cannot_be_recorded_is_said_and_is_a_database_failure(tmp_path):
    hardware = ShaperHardware()
    r, _ = both_rig(tmp_path, hardware)
    said = []
    r.say = said.append
    r.start_both(1, 2, 7)
    hardware.shaper = FOREIGN_TABLE
    record = r.store.event

    def event(session, kind, text, boot):
        if kind == "shaper_left":
            raise sqlite3.Error("disk full")
        return record(session, kind, text, boot)

    r.store.event = event
    del hardware.written[:], said[:]
    failed = r._apply(r.state, RevertAll((), journal=True, shaper=base_of(RIG_TABLE)))
    assert isinstance(failed, DatabaseFailed)
    assert failed.error == "the Curve Shaper left as it is could not be recorded: disk full"
    assert (hardware.written, hardware.shaper, said) == ([], FOREIGN_TABLE, [FOREIGN_SAID])


@pytest.mark.req("VERDICT.46", "A2.both.left")
@pytest.mark.parametrize("journal", [False, True], ids=["not journaled", "the journal failed"])
def test_a_revert_the_database_takes_no_part_in_says_everything_stores_nothing_and_asks_it_once_at_most(
    tmp_path, monkeypatch, journal
):
    hardware = ShaperHardware()
    r, _ = both_rig(tmp_path, hardware)
    said, asked, stored = [], [], []
    r.start_both(1, 2, 7)
    hardware.shaper, hardware.co, hardware.refuse = FOREIGN_TABLE, {0: -9, 1: -4, 8: -2}, 1
    r.resident = {0: -5, 1: -4, 8: -2}
    r.say = said.append

    def full(_acting, core, _value):
        asked.append(core)
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(r, "_journal", full)
    monkeypatch.setattr(r.store, "event", lambda *line: stored.append(line))
    revert = RevertAll(((0, 0), (1, 0), (8, 0)), journal=journal, shaper=base_of(RIG_TABLE))
    failed = r._apply(r.state, revert)
    assert [line.split(":")[0] for line in said] == ["co_left", "revert_failed", "shaper_left"]
    assert (hardware.co, hardware.shaper, stored) == ({0: -9, 1: -4, 8: 0}, FOREIGN_TABLE, [])
    assert asked == ([1] if journal else [])
    assert (failed is None) is not journal
    assert failed is None or failed.error == "the CO journal failed during a revert: disk full"


@pytest.mark.req("A2.both.left", "A2.both.base")
@pytest.mark.parametrize(
    "reads",
    [{}, {"shaper": None}, {"shaper_reads": "unreadable: injected"}],
    ids=["its own table", "0 on every band", "unreadable"],
)
def test_a_revert_writes_back_a_curve_shaper_that_reads_as_its_own_as_0_or_not_at_all_and_says_no_failure(
    tmp_path, reads
):
    r, hardware, said = reverted_over(tmp_path, **reads)
    assert hardware.written == [base_of(RIG_TABLE)]
    assert said == []
    assert rows(r, "SELECT id FROM tuner_events WHERE severity IN ('shaper_left', 'revert_failed')") == []


@pytest.mark.req("A2.both.left")
def test_a_revert_the_user_asked_for_writes_the_curve_shaper_back_over_another_program_s_table(tmp_path):
    r, hardware, said = reverted_over(tmp_path, asked=True, shaper=FOREIGN_TABLE)
    assert (hardware.written, hardware.shaper) == ([base_of(RIG_TABLE)], base_of(RIG_TABLE))
    assert said == []


@pytest.mark.req("A2.both.left", "VERDICT.sleep")
def test_a_curve_shaper_after_a_sleep_is_written_back_only_when_it_reads_the_table_the_boot_set(tmp_path):
    slept = {"asleep_seconds": lambda: live.SLEEP_GAP_S + 1.0}
    r, hardware, said = reverted_over(tmp_path, shaper=FOREIGN_TABLE, **slept)
    assert (hardware.written, said) == ([], [FOREIGN_SAID])
    r.state = replace(r.state, setup=(("bios", "A"), (SHAPER, table_words(FOREIGN_TABLE))))
    hardware.asleep_seconds = lambda: 0.0
    r._apply(r.state, RevertAll((), journal=True, shaper=base_of(RIG_TABLE)))
    assert (hardware.written, said) == ([], [FOREIGN_SAID, FOREIGN_SAID])
    hardware.asleep_seconds = slept["asleep_seconds"]
    r._apply(r.state, RevertAll((), journal=True, shaper=base_of(RIG_TABLE)))
    assert (hardware.written, said) == ([base_of(RIG_TABLE)], [FOREIGN_SAID, FOREIGN_SAID])


@pytest.mark.req("A2.both.left")
def test_a_both_session_paused_by_another_program_s_shaper_table_keeps_that_table_and_names_it(tmp_path):
    hardware = ShaperHardware()
    r, _ = both_rig(tmp_path, hardware)
    said = []
    r.say = said.append
    r.start_both(1, 2, 7)
    hardware.shaper = FOREIGN_TABLE
    final = r.run_until_rest(0.01)
    assert (final.lifecycle, final.pause.reason) == (Lifecycle.PAUSED, PauseReason.SETUP_CHANGED)
    assert hardware.shaper == FOREIGN_TABLE
    assert FOREIGN_SAID in said
    assert not any(line.startswith("revert_failed") for line in said)


@pytest.mark.req("A2.both.start", "L24.fresh")
def test_a_both_start_reads_the_shaper_after_the_preflight_another_program_could_have_written_it_under(tmp_path):
    hardware = ShaperHardware()
    r, _ = both_rig(tmp_path, hardware)

    def preflight():
        hardware.shaper = OTHER_TABLE
        return None, ()

    hardware.preflight = preflight
    r.start_both(1, 2, 7)
    assert r.refused.startswith("the Curve Shaper is not 0")
    assert (hardware.shaper, hardware.written) == (OTHER_TABLE, [])


@pytest.mark.req("A2.both.start")
def test_the_rig_refuses_a_both_start_from_a_parent_it_cannot_read_or_split(tmp_path):
    r, db = both_rig(tmp_path)
    r.start_both(5, 2, 7)
    assert r.refused == "session 5 is not stored"
    db._execute_raw("UPDATE tuner_tests SET coverage_json = NULL")
    r.start_both(1, 2, 7)
    assert r.refused == (
        "session 1's split is refused: core 0 has no single-core pass with covered seconds shallower than every "
        "failure charged to it"
    )
    assert r.hardware.written == []


class ShaperSmu(FakeSmu):
    def __init__(self, answer=None, raises=None):
        super().__init__()
        self.answer, self.raises, self.bands = answer, raises, None

    def set_curve_shaper(self, bands):
        if self.raises is not None:
            raise self.raises
        self.bands = bands
        return self.answer

    def put_back_curve_shaper(self, bands):
        self.sent_back = bands
        return self.set_curve_shaper(bands)


@pytest.mark.req("A2.both.write")
def test_the_smu_adapter_writes_the_table_in_the_bios_order_only_when_asked_and_names_a_refusal():
    said = []
    dry = live_hw.SmuHardware(ShaperSmu(), False, said.append, warm, vcache="none")
    assert (dry.write_shaper(RIG_TABLE), dry.smu.bands) == (None, None)
    real = live_hw.SmuHardware(ShaperSmu(), True, said.append, warm, vcache="none")
    assert real.write_shaper(tuple(reversed(RIG_TABLE))) is None
    assert real.smu.bands == tuple(points for _, points in RIG_TABLE)
    assert said == [
        f"dry: the Curve Shaper would be set to {table_words(RIG_TABLE)}",
        f"Curve Shaper set to {table_words(tuple(reversed(RIG_TABLE)))}, read back the same",
    ]
    refused = live_hw.SmuHardware(ShaperSmu("the read-back gave None"), True, said.append, warm, vcache="none")
    assert refused.write_shaper(RIG_TABLE) == "the read-back gave None"
    raised = live_hw.SmuHardware(ShaperSmu(raises=OSError(5, "EIO")), True, said.append, warm, vcache="none")
    assert raised.write_shaper(RIG_TABLE) == "the SMU write raised OSError(5, 'EIO')"
    short = live_hw.SmuHardware(ShaperSmu(), True, said.append, warm, vcache="none")
    assert short.write_shaper(RIG_TABLE[:-1]) == "the SMU write raised KeyError('Max')"
    assert (short.smu.bands, len(said)) == (None, 2)


@pytest.mark.req("A2.both.write", "H5.w.read")
def test_the_smu_adapter_sends_a_table_back_by_the_write_that_needs_no_reading_first():
    said = []
    dry = live_hw.SmuHardware(ShaperSmu(), False, said.append, warm, vcache="none")
    assert (dry.put_back_shaper(RIG_TABLE), dry.smu.bands) == (None, None)
    real = live_hw.SmuHardware(ShaperSmu(), True, said.append, warm, vcache="none")
    assert real.write_shaper(RIG_TABLE) is None
    assert not hasattr(real.smu, "sent_back")
    assert real.put_back_shaper(tuple(reversed(RIG_TABLE))) is None
    assert real.smu.sent_back == tuple(points for _, points in RIG_TABLE)
    assert said[0] == f"dry: the Curve Shaper would be set to {table_words(RIG_TABLE)}"
    unread = live_hw.SmuHardware(ShaperSmu("the read-back gave None"), True, said.append, warm, vcache="none")
    assert unread.put_back_shaper(RIG_TABLE) == "the read-back gave None"
    raised = live_hw.SmuHardware(ShaperSmu(raises=OSError(5, "EIO")), True, said.append, warm, vcache="none")
    assert raised.put_back_shaper(RIG_TABLE) == "the SMU write raised OSError(5, 'EIO')"


@pytest.mark.parametrize(
    ("argv", "problem"),
    [
        (["--resume", "--session", "1", "--both", "4"], "go with a new session only"),
        (["--start", "--both", "4", "--cores", "0"], "--both takes its parent's configuration"),
        (["--start", "--both", "4", "--config", "c.json"], "--both takes its parent's configuration"),
    ],
)
@pytest.mark.req("A2.both.start")
def test_the_driver_takes_both_with_start_alone_and_no_configuration(argv, problem, capsys):
    with pytest.raises(SystemExit):
        live_hw.parse(["--state-dir", "s", *argv])
    assert problem in capsys.readouterr().err


@pytest.mark.req("A2.both.start", "A2.both.result")
def test_the_driver_starts_both_mode_from_the_named_parent_and_names_the_table_at_rest(tmp_path):
    r, _ = both_rig(tmp_path)
    said = []
    args = live_hw.parse(["--state-dir", str(tmp_path), "--start", "--both", "1", "--seed", "3"])
    assert live_hw._run(args, r, said.append) == live_hw.EXIT_COMPLETED
    assert "order seed 3, given" in said
    finals = "0=-4 (proven, fb None), 1=-1 (proven, fb None), 8=-2 (proven, fb None)"
    assert said[-1] == f"values: {finals}; Curve Shaper {table_words(RIG_TABLE)}"


@pytest.mark.req("A2.both.result")
def test_the_driver_names_no_curve_shaper_at_rest_for_a_session_without_a_table(tmp_path):
    r, _ = both_rig(tmp_path)
    said = []
    args = live_hw.parse(["--state-dir", str(tmp_path), "--session", "1", "--validate"])
    assert live_hw._run(args, r, said.append) == live_hw.EXIT_COMPLETED
    assert said[-1] == "values: 0=-4 (proven, fb None), 1=-1 (proven, fb None), 8=-2 (proven, fb None)"


OTHER_TABLE = tuple((name, (-3, -2, -1) if name == "Low" else (0, 0, 0)) for name, _ in RIG_TABLE)


@dataclass
class AnotherToolRunner(FakeRunner):
    def run(self, spec, stop, sink=None):
        self.hardware.shaper = OTHER_TABLE
        return super().run(spec, stop, sink)


@pytest.mark.req("A2.both.setup")
def test_the_rig_reads_the_shaper_again_after_a_pause_wrote_it_back_to_0(tmp_path):
    r, _ = both_rig(tmp_path)
    r.start_both(1, 2, 7)
    r.signals.append(PauseRequest())
    paused = r.run_until_rest(0.01)
    assert paused.pause.reason is PauseReason.USER
    assert (r.hardware.shaper, dict(r.setup)[SHAPER]) == (base_of(RIG_TABLE), SHAPER_ZERO)


@pytest.mark.req("A2.both.left")
def test_a_shaper_another_tool_moved_while_a_test_ran_stays_until_a_continue_writes_the_table_again(tmp_path):
    r, _ = both_rig(tmp_path)
    r.runner = AnotherToolRunner(r.hardware)
    r.start_both(1, 2, 7)
    paused = r.run_until_rest(0.01)
    assert (paused.pause.reason, paused.pause.detail) == (
        PauseReason.SETUP_CHANGED,
        "Curve Shaper moved by another tool. Put it back and Resume, or Continue.",
    )
    assert (r.hardware.shaper, dict(r.setup)[SHAPER]) == (OTHER_TABLE, table_words(OTHER_TABLE))
    r = rig(tmp_path, r.hardware, FakeRunner(r.hardware), db=r.store.db)
    r.resume(2)
    again = r.run_until_rest(0.01)
    assert (again.lifecycle, again.pause.reason) == (Lifecycle.PAUSED, PauseReason.SETUP_CHANGED)
    assert (r.hardware.shaper, r.hardware.written) == (OTHER_TABLE, [RIG_TABLE])
    r.continue_on_setup(acknowledged=False)
    assert (r.refused, r.state.session_id) == (None, 3)
    assert (r.hardware.shaper, r.hardware.written) == (RIG_TABLE, [RIG_TABLE, RIG_TABLE])
    r.signals.append(PauseRequest())
    assert r.run_until_rest(0.01).pause.reason is PauseReason.USER
    assert r.hardware.shaper == base_of(RIG_TABLE)
    r.resume(3)
    final = r.run_until_rest(0.01)
    assert (final.lifecycle, r.hardware.shaper) == (Lifecycle.COMPLETED, RIG_TABLE)
    r.hardware.boot, r.hardware.clean, r.hardware.shaper = "boot-b", True, None
    r.hardware.co = dict.fromkeys(PARENT_CO, 0)
    later = rig(tmp_path, r.hardware, FakeRunner(r.hardware), db=r.store.db)
    later.validate(3)
    assert (later.refused, later.state.lifecycle) == (None, Lifecycle.RUNNING)


@pytest.mark.req("G12.row", "U22.named")
@pytest.mark.parametrize("found", ["0/0/0", "unreadable: injected"], ids=["0 on every band", "unreadable"])
def test_a_core_a_cut_both_test_names_is_not_judged_when_the_shaper_was_not_at_its_table(tmp_path, found):
    r, _ = both_rig(tmp_path)
    r.runner = CutRunner(r.hardware, cut=Group.SILICON, stage=Stage.MEMORY)
    r.start_both(1, 2, 7)
    stepped_until(r, lambda: r.worker is not None and r.state.flow.stage is Stage.MEMORY)
    cut, held = r.state.slot, [(record.value, record.fb) for record in r.state.cores]
    core = min(cut.spec.vector, key=lambda pair: pair[1])[0]
    reads = table_words(base_of(RIG_TABLE)) if found == "0/0/0" else found
    r.hardware.shaper_reads = reads
    sent_back = r.hardware.put_back_shaper

    def put_back(bands):
        r.hardware.shaper_reads = None
        return sent_back(bands)

    r.hardware.put_back_shaper = put_back
    r.signals.append(PauseRequest())
    assert r.run_until_rest(0.01).pause.reason is PauseReason.USER
    [row] = rows(r, "SELECT verdict, detail FROM tuner_tests WHERE token=?", (cut.token,))
    told = f"not judged: the Curve Shaper read {reads} when the test was stopped, not its table"
    assert row == {"verdict": "apparatus", "detail": f"{told}; computation: core {core}"}
    assert [(record.value, record.fb) for record in r.state.cores] == held
    r.resume(2)
    assert (r.state.lifecycle, r.hardware.shaper) == (Lifecycle.RUNNING, RIG_TABLE)
    assert r.run_until_rest(0.01).lifecycle is Lifecycle.COMPLETED


@pytest.mark.req("G12.row", "U22.named")
@pytest.mark.parametrize("by_another", [False, True], ids=["its own table sent back", "another tool's table"])
@pytest.mark.parametrize("refused", [False, True], ids=["sent back", "its own table still on"])
def test_a_core_a_cut_both_test_names_is_judged_unless_another_tool_wrote_the_shaper(tmp_path, by_another, refused):
    r, _ = both_rig(tmp_path)
    r.runner = CutRunner(r.hardware, cut=Group.SILICON, stage=Stage.MEMORY)
    r.start_both(1, 2, 7)
    stepped_until(r, lambda: r.worker is not None and r.state.flow.stage is Stage.MEMORY)
    cut, held = r.state.slot, [(record.value, record.fb) for record in r.state.cores]
    core = min(cut.spec.vector, key=lambda pair: pair[1])[0]
    if by_another:
        r.hardware.shaper = OTHER_TABLE
    r.hardware.refuse_shaper = int(refused)
    r.signals.append(PauseRequest())
    r.run_until_rest(0.01)
    [row] = rows(r, "SELECT verdict, detail FROM tuner_tests WHERE token=?", (cut.token,))
    if by_another:
        told = "not judged: setup_changed: Curve Shaper moved by another tool. Put it back and Resume, or Continue."
        assert row == {"verdict": "apparatus", "detail": f"{told}; computation: core {core}"}
        assert [(record.value, record.fb) for record in r.state.cores] == held
    else:
        assert row == {"verdict": "silicon", "detail": f"computation: core {core}"}
        assert r.state.core(core).fb == dict(cut.spec.vector)[core]


@pytest.mark.parametrize("clean", [True, False])
@pytest.mark.req("A2.both.start")
def test_the_rig_refuses_a_both_start_on_a_parent_whose_boot_crashed_over_an_unproven_value(tmp_path, clean):
    hardware = ShaperHardware(boot="boot-b", clean=clean)
    r, _ = both_rig(tmp_path, hardware)
    r.store.journal_confirm(r.store.journal_intent(1, 0, -7, "boot-a", 0))
    r.start_both(1, 2, 7)
    refusal = (
        "the boot session 1 completed in crashed, while cores 0 held unproven values, and a completed session has no "
        "step that attributes it: start a new session"
    )
    assert (r.refused, r.hardware.written) == ((None, [RIG_TABLE]) if clean else (refusal, []))


@pytest.mark.req("L18.d.4.death")
def test_a_core_named_after_the_machine_died_while_the_curve_shaper_was_written_fails_at_no_co_it_never_held(
    tmp_path, monkeypatch
):
    hardware = ShaperHardware()
    died, db = both_rig(tmp_path, hardware)

    def die(_bands):
        raise Killed

    monkeypatch.setattr(hardware, "write_shaper", die)
    with pytest.raises(Killed):
        died.start_both(1, 2, 7)
    assert set(hardware.co.values()) == {0}
    assert {row["value"] for row in rows(died, "SELECT value FROM tuner_co_journal WHERE session_id=2")} == {0}
    after = ShaperHardware(boot="boot-b", records=named_by_the_next_boot(0))
    again = rig(tmp_path, after, FakeRunner(after), db=db)
    before = rows(again, "SELECT MAX(id) AS id FROM tuner_events")[0]["id"] or 0
    again.resume(2)
    core = again.state.core(0)
    assert (core.value, core.fb, core.crash_count) == (PARENT_CO[0], None, 0)
    assert judged_since(again, before) == [
        "last boot crashed, no core named, incidents 1 of 2",
        "core 0 at its stock value, uncorrected machine check, incidents 1 of 2",
    ]


@pytest.mark.req("L18.d.4.1")
@pytest.mark.parametrize(
    ("parent_wrote", "another_after", "counted"),
    [(False, False, (Incident.CRASH,)), (True, False, (Incident.CRASH,)), (True, True, ())],
    ids=["parent of an earlier boot", "parent of this boot", "another session wrote after it began"],
)
def test_a_crash_while_a_both_start_writes_the_curve_shaper_is_counted_unless_another_session_wrote_after_it_began(
    tmp_path, monkeypatch, parent_wrote, another_after, counted
):
    hardware = ShaperHardware(co=dict(PARENT_CO) if parent_wrote else {0: 0, 1: 0, 8: 0})
    died, db = both_rig(tmp_path, hardware)
    for core, value in PARENT_CO.items() if parent_wrote else ():
        died.store.journal_confirm(died.store.journal_intent(1, core, value, "boot-a", time.monotonic_ns()))

    def die(_bands):
        raise Killed

    monkeypatch.setattr(hardware, "write_shaper", die)
    with pytest.raises(Killed):
        died.start_both(1, 2, 7)
    if another_after:
        died.store.journal_confirm(died.store.journal_intent(1, 0, -1, "boot-a", time.monotonic_ns()))
    after = ShaperHardware(boot="boot-b")
    again = rig(tmp_path, after, FakeRunner(after), db=db)
    again.resume(2)
    assert (again.state.incidents, again.state.resume_streak) == (counted, 0)


@pytest.mark.req("BOTH.stock")
def test_a_load_that_fails_with_every_co_at_0_and_the_table_on_names_the_table_beside_stock():
    fake = fresh(2, [-1, -3], 2, max_offset=-5, k_1t=1, k_2t=1, wait_between_cores_s=0.0)
    fake.edges_hot = fake.edges_transient = {0: 0, 1: -2}
    fake.setup = SETUP
    start(fake)
    run_to_rest(fake, 4000)
    fake.post(StartBoth(1, 2, 7))
    judged = fake.verdict_for
    fake.verdict_for = lambda spec: (
        Report(Group.SILICON, spec.seconds) if spec.load is Load.IDLE and fake.max_point() else judged(spec)
    )
    run_to_rest(fake, 4000)
    pause = fake.state.pause
    assert (values(fake), pause.reason) == ({0: 0, 1: 0}, PauseReason.STOCK_UNSTABLE)
    assert pause.detail == (
        "the all-core load fails with every owned core at 0, with the Curve Shaper at " + table_words(fake.state.shaper)
    )

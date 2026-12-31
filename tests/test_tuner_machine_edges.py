from __future__ import annotations

import copy
import math
from dataclasses import fields, replace

import pytest

from corecycler.tuner.machine import bisect, search
from corecycler.tuner.machine.resume import expected_on
from corecycler.tuner.machine.session import ALLCORE_LOADS, ASK_ON, config_problem, reconstruct, stored, transition
from corecycler.tuner.machine.types import (
    KNOB_FLOOR,
    Announce,
    CloseDb,
    Commit,
    CoNotHeld,
    ContinuationDue,
    ContinueOnSetup,
    CoreRecord,
    CrashEvidenceRead,
    DatabaseFailed,
    Evidence,
    FailContext,
    Flow,
    Incident,
    InFlight,
    InternalError,
    KernelLogRead,
    Klass,
    Lifecycle,
    Live1,
    Load,
    MachineConfig,
    MarkSurvived,
    Mode,
    Pause,
    PauseReason,
    Phase,
    ReadCrashEvidence,
    Report,
    RestartOnSetup,
    RevertAll,
    SessionState,
    SmuRefused,
    Stage,
    Start,
    Stored,
    Supersede,
    ValidateProfile,
    Waiting,
    WorkerReported,
    World,
    WriteCO,
    WriteShaper,
)
from corecycler.tuner.machine.types import (
    TestSpec as Spec,
)
from corecycler.tuner.orders import Method
from tests import _tuner_world
from tests._tuner_world import (
    SHAPER_SET,
    Abort,
    Broken,
    Close,
    Fake,
    Group,
    PauseRequest,
    Resume,
    fresh,
    run_to_rest,
    start,
)
from tests.test_tuner_futures import act, false_failure, tiny, user_resume

CFG = MachineConfig(Mode.CO, Method.SEQUENTIAL, (0, 1), max_offset=-20, k_1t=2)
LAYOUT = World(
    cpus_of=((0, (0, 1)), (1, (2, 3))), domain_of=((0, 0), (1, 0)), bios_co=((0, 0), (1, 0)), co_range=(-50, 10)
)


def refusal(state: SessionState, event, world: World = LAYOUT) -> str:
    result = transition(state, event, world)
    assert result.state == state
    assert result.effects == ()
    assert result.refused is not None
    return result.refused


def dropped(state: SessionState, event, world: World = LAYOUT) -> None:
    result = transition(state, event, world)
    assert result.state == state
    assert result.refused is None
    assert all(type(effect).__name__ == "Announce" for effect in result.effects)


def running_fake():
    fake = fresh(2, [-12, -6], 1, max_offset=-20, k_1t=2)
    start(fake)
    return fake


@pytest.mark.req("PRELUDE.4c")
@pytest.mark.parametrize(
    ("report", "marks"),
    [
        (Report(Group.PASS, 1.0), True),
        (Report(Group.SILICON, 1.0), True),
        (Report(Group.THERMAL, 1.0), True),
        (Report(Group.APPARATUS, 1.0, detail="tool died"), False),
        (Report(Group.ENVIRONMENT, 1.0, unblamed_corrected=True), False),
        (Report(Group.PASS, 0.0, skipped="no memory to give the lanes"), False),
    ],
)
def test_only_a_test_that_ran_and_saw_nothing_unblamed_marks_its_values_survived(report, marks):
    fake = running_fake()
    while fake.worker is None:
        assert fake.progress()
    result = transition(fake.state, WorkerReported(fake.worker.token, report), fake.world())
    assert any(isinstance(effect, MarkSurvived) for effect in result.effects) is marks


def _reported_after_two_resumes(fake, report, **flow):
    state = replace(fake.state, resume_streak=2, flow=replace(fake.state.flow, **flow))
    result = transition(state, WorkerReported(fake.worker.token, report), fake.world())
    marked = any(isinstance(effect, MarkSurvived) for effect in result.effects)
    return marked, result.state.resume_streak


@pytest.mark.req("PRELUDE.4d")
def test_the_resume_streak_is_reset_by_a_test_that_marks_survival_and_by_no_other():
    fake = running_fake()
    while fake.worker is None:
        assert fake.progress()
    assert _reported_after_two_resumes(fake, Report(Group.PASS, 1.0)) == (True, 0)
    spec = fake.worker.spec
    recurring = Report(Group.ENVIRONMENT, 1.0, unblamed_corrected=True)
    seen_once = {"q5": (((spec.core, spec.value), 1),), "q5_others": (spec.core,)}
    assert _reported_after_two_resumes(fake, recurring, **seen_once) == (False, 2)
    while fake.worker is None or fake.worker.spec.load is not Load.HOT:
        assert fake.progress()
    evidence = Report(Group.APPARATUS, 1.0, evidence=(Evidence(0, True),))
    assert _reported_after_two_resumes(fake, evidence) == (False, 2)
    fake.memory_skip = "no memory to give the lanes"
    while fake.worker is None or fake.worker.spec.load is not Load.MEMORY:
        assert fake.progress()
    skipped = Report(Group.PASS, 0.0, skipped=fake.memory_skip)
    assert _reported_after_two_resumes(fake, skipped) == (False, 2)


@pytest.mark.req("L19.d.soak", "U22", "L16.G8")
@pytest.mark.parametrize("load", [Load.HOT, Load.SOAK])
def test_a_pause_during_an_all_core_test_stops_it_at_once_and_resume_runs_the_same_test_again(load):
    fake = running_fake()
    while fake.worker is None or fake.worker.spec.load is not load:
        assert fake.progress()
    cut = fake.worker.spec
    fake.post(PauseRequest())
    assert (fake.state.lifecycle, fake.state.pause.reason) == (Lifecycle.PAUSED, PauseReason.USER)
    assert fake.worker is None
    assert {core: fake.co[core] for core, _ in fake.state.baseline} == dict(fake.state.baseline)
    fake.post(Resume(1))
    while fake.worker is None:
        assert fake.progress()
    assert (fake.worker.spec.stage, fake.worker.spec.load, fake.worker.spec.vector) == (cut.stage, cut.load, cut.vector)


def cut_by_a_pause():
    fake = running_fake()
    while fake.worker is None or fake.worker.spec.load is not Load.HOT:
        assert fake.progress()
    cut = fake.worker
    paused = transition(fake.state, PauseRequest(), fake.world()).state
    core = min(cut.spec.vector, key=lambda pair: pair[1])[0]
    return fake, cut, paused, core


@pytest.mark.req("U22.named")
def test_a_cut_all_core_test_s_report_naming_a_core_is_judged_as_its_stage_s_named_failure():
    fake, cut, paused, core = cut_by_a_pause()
    held = dict(cut.spec.vector)[core]
    assert held < 0
    report = Report(Group.SILICON, 3.0, named=(core,), detail=f"computation: core {core} in the final output scan")
    result = transition(paused, WorkerReported(cut.token, report), fake.world())
    rec = result.state.core(core)
    assert (rec.value, rec.fb) == (held + CFG.fine_step, held)
    assert (result.state.lifecycle, result.state.pause.reason, result.state.pause.cut) == (
        Lifecycle.PAUSED,
        PauseReason.USER,
        None,
    )
    assert [effect.stored.cores for effect in result.effects if isinstance(effect, Commit)] == [result.state.cores]
    [said] = [effect.text for effect in result.effects if isinstance(effect, Announce) and effect.kind == "cut_judged"]
    assert f"core {core}" in said and report.detail in said
    again = transition(result.state, WorkerReported(cut.token, report), fake.world())
    assert (again.state, again.effects) == (result.state, ())


@pytest.mark.req("U22.named")
@pytest.mark.parametrize(
    ("report", "earlier"),
    [
        (Report(Group.PASS, 3.0), 0),
        (Report(Group.APPARATUS, 3.0, detail="cut_short: stopped before the end of its stress"), 0),
        (Report(Group.SILICON, 3.0, detail="the stress process crashed"), 0),
        (Report(Group.THERMAL, 3.0, named=(0,)), 0),
        (Report(Group.SILICON, 3.0, named=(0,), evidence=(Evidence(1, True),)), 0),
        (Report(Group.SILICON, 3.0, named=(0,)), 1),
    ],
)
def test_a_cut_all_core_test_s_report_naming_no_failing_core_or_carrying_a_record_or_another_test_s_is_dropped(
    report, earlier
):
    fake, cut, paused, _ = cut_by_a_pause()
    assert paused.pause.cut == cut
    result = transition(paused, WorkerReported(cut.token - earlier, report), fake.world())
    assert (result.state, result.effects) == (paused, ())


@pytest.mark.req("G12.row", "U22.named")
def test_a_core_a_cut_all_core_test_names_is_not_judged_under_a_setup_another_tool_moved():
    fake, cut, paused, core = cut_by_a_pause()
    report = Report(Group.SILICON, 3.0, named=(core,), detail="computation")
    fake.setup = tuple(sorted((*fake.setup, SHAPED_NOW)))
    result = transition(paused, WorkerReported(cut.token, report), fake.world())
    assert (result.state, result.effects) == (paused, ())


def _lose_the_verdict(fake) -> None:
    fake.faults.fail_commits = 1
    fake.deliver(Report(Group.SILICON, 1.0))
    fake.post(Resume(1))


def _dead_boot(fake) -> None:
    fake.crash()
    fake.post(Resume(1))


def _lose_the_verdict_to_a_dead_boot(fake) -> None:
    fake.faults.fail_commits = 1
    fake.deliver(Report(Group.SILICON, 1.0))
    _dead_boot(fake)


UNNAMED_SOAK_FAILURES = {
    "silicon naming no core": lambda fake: fake.deliver(Report(Group.SILICON, 1.0)),
    "silicon with a steady tail": lambda fake: fake.deliver(
        Report(Group.SILICON, 1.0, context=FailContext(steady=True, working=(0, 1), paused=False))
    ),
    "an unblamed record": lambda fake: fake.deliver(Report(Group.ENVIRONMENT, 1.0, detail="soft lockup on CPU 3")),
    "a lost verdict": _lose_the_verdict,
    "a dead boot": _dead_boot,
    "a lost verdict at a dead boot": _lose_the_verdict_to_a_dead_boot,
}


def _judged_lines(fake) -> list[str]:
    return [line.removeprefix("judged: ") for line in fake.log if line.startswith("judged: ")]


JUDGED_WITHOUT_A_VERDICT = [
    (Stage.SEARCH, 1, _dead_boot, "core 1 at {value}, last boot crashed, now at {now}"),
    (Stage.LIVE1, 1, _dead_boot, "core 1 live1 test at {value}, last boot crashed, no core named"),
    (Stage.STEADY, 0, _dead_boot, "steady test, last boot crashed, no core named"),
    (Stage.SEARCH, 1, _lose_the_verdict, "core 1 search test at {value}, result lost with the database, failed"),
    (Stage.LIVE1, 1, _lose_the_verdict, "core 1 live1 test at {value}, result lost with the database, failed"),
    (Stage.STEADY, 0, _lose_the_verdict, "steady test, result lost with the database, failed"),
]


@pytest.mark.req("EVENTS.judged")
@pytest.mark.parametrize(
    ("stage", "core", "ends", "says"),
    JUDGED_WITHOUT_A_VERDICT,
    ids=[f"{stage.value}{ends.__name__}" for stage, _, ends, _ in JUDGED_WITHOUT_A_VERDICT],
)
def test_a_crash_or_a_lost_result_says_in_one_line_what_it_failed(stage, core, ends, says):
    fake = running_fake()
    while fake.worker is None or (fake.worker.spec.stage, fake.worker.spec.core) != (stage, core):
        assert fake.progress()
    tested = fake.worker.spec
    assert tested.value != 0
    assert _judged_lines(fake) == []
    ends(fake)
    now = fake.state.core(core).value
    assert _judged_lines(fake) == [says.format(value=tested.value, now=now)]
    assert (now != tested.value) is (stage is not Stage.STEADY and "no core named" not in says)


UNFAILED = {
    "a pass": Report(Group.PASS, 60.0),
    "a first hang": Report(Group.SUSPECT, 60.0, suspect="hung"),
    "kernel trouble": Report(Group.ENVIRONMENT, 60.0, detail="soft lockup on CPU 3"),
    "a refused program": Report(Group.APPARATUS, 1.0, detail="injected"),
}


@pytest.mark.req("VERDICT.47")
@pytest.mark.parametrize("comes", ["by a resume", "by a dead boot"])
@pytest.mark.parametrize("report", list(UNFAILED))
@pytest.mark.parametrize("stage", [Stage.SEARCH, Stage.LIVE1, Stage.STEADY, Stage.MEMORY])
def test_a_result_that_failed_nothing_and_was_lost_with_the_database_moves_nothing_and_its_test_runs_again(
    stage, report, comes
):
    fake = running_fake()
    while fake.worker is None or fake.worker.spec.stage is not stage or fake.worker.spec.value == 0:
        assert fake.progress()
    tested, before = fake.worker.spec, [(r.value, r.fb, r.crash_count) for r in fake.db.cores]
    fake.faults.fail_commits = 1
    fake.deliver(UNFAILED[report])
    assert fake.state.pause.reason is PauseReason.DATABASE
    if comes == "by a dead boot":
        fake.crash()
    fake.post(Resume(1))
    assert [(r.value, r.fb, r.crash_count) for r in fake.state.cores] == before
    assert _judged_lines(fake) == (["last boot crashed, no core named, incidents 1 of 2"] if fake.boot else [])
    while fake.worker is None:
        assert fake.progress()
    again = fake.worker.spec
    assert (again.stage, again.core, again.value, again.load) == (tested.stage, tested.core, tested.value, tested.load)


@pytest.mark.req("VERDICT.47")
def test_a_second_hang_at_the_same_value_and_a_repeated_unblamed_error_are_failures_when_they_are_lost_too():
    for report in (
        Report(Group.SUSPECT, 60.0, suspect="hung"),
        Report(Group.ENVIRONMENT, 60.0, unblamed_corrected=True),
    ):
        fake = running_fake()
        while fake.worker is None or fake.worker.spec.value == 0:
            assert fake.progress()
        tested = fake.worker.spec
        fake.deliver(report)
        while fake.worker is None or fake.worker.spec.core != tested.core:
            assert fake.progress()
        assert fake.worker.spec.value == tested.value
        fake.faults.fail_commits = 1
        fake.deliver(report)
        fake.post(Resume(1))
        assert fake.state.core(tested.core).fb == tested.value


@pytest.mark.req("EVENTS.judged", "VERDICT.47", "L05.G2")
def test_a_result_lost_at_stock_moves_no_value_and_pauses_as_stock_unstable_with_no_judged_line():
    fake = fresh(2, [0, -2], 1, max_offset=-5, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.value != 0:
        assert fake.progress()
    tested = fake.worker.spec
    assert tested.stage is Stage.SEARCH
    cores = fake.db.cores
    _lose_the_verdict(fake)
    assert [(r.value, r.fb) for r in fake.state.cores] == [(r.value, r.fb) for r in cores]
    pause = fake.state.pause
    assert pause is not None and (pause.reason, pause.detail, pause.cores) == (
        PauseReason.STOCK_UNSTABLE,
        f"core {tested.core} failed at its stock value",
        (tested.core,),
    )
    assert _judged_lines(fake) == []


@pytest.mark.req("EVENTS.judged")
@pytest.mark.parametrize(
    ("stage", "names"), [(Stage.SEARCH, "core 0 crashed at 0"), (Stage.STEADY, "with every owned core at 0")]
)
def test_a_crash_at_stock_is_named_by_its_pause_alone(stage, names):
    fake = fresh(2, [0, 0], 1, max_offset=-5, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not stage or fake.worker.spec.value != 0:
        assert fake.progress()
    _dead_boot(fake)
    assert (fake.state.pause.reason, names in fake.state.pause.detail) == (PauseReason.STOCK_UNSTABLE, True)
    assert _judged_lines(fake) == []


@pytest.mark.req("EVENTS.judged")
def test_a_crash_that_names_no_core_says_how_many_incidents_the_session_counts():
    fake = running_fake()
    fake.crash(shared=True)
    fake.post(Resume(1))
    assert fake.state.incidents == (Incident.CRASH,)
    assert _judged_lines(fake) == ["last boot crashed, no core named, incidents 1 of 2"]


@pytest.mark.req("EVENTS.judged")
@pytest.mark.parametrize("corrected", [True, False])
def test_a_machine_check_between_tests_says_where_it_failed_its_core_and_where_the_core_is_now(corrected):
    fake = running_fake()
    while fake.state.flow.stage is not Stage.LIVE1 or fake.worker is not None:
        assert fake.progress()
    was = fake.state.core(1).value
    fake.post(KernelLogRead(fake.state.slot.token, (Evidence(1, corrected, was),)))
    now = fake.state.core(1).value
    record = "corrected machine check" if corrected else "uncorrected machine check"
    assert now > was
    assert _judged_lines(fake) == [f"core 1 at {was}, {record}, now at {now}"]


@pytest.mark.req("EVENTS.judged")
def test_a_machine_check_on_a_core_at_stock_says_how_many_incidents_the_session_counts():
    fake = fresh(2, [-12, 0], 1, max_offset=-20, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not Stage.LIVE1:
        assert fake.progress()
    fake.deliver(Report(Group.PASS, 1.0, evidence=(Evidence(1, True),)))
    assert fake.state.incidents == (Incident.STOCK_MACHINE_CHECK,)
    assert _judged_lines(fake) == ["core 1 at its stock value, corrected machine check, incidents 1 of 2"]


def _next_spec(fake) -> Spec:
    while fake.worker is None:
        assert fake.progress()
    return fake.worker.spec


@pytest.mark.req("SOAK.bisect", "SOAK.bisect.culprit", "L16.G4", "L16.G6", "G6.soak", "L18.d.4.4.soak", "RV6")
@pytest.mark.parametrize("group_fails", [Group.SILICON, Group.ENVIRONMENT])
@pytest.mark.parametrize("fails", list(UNNAMED_SOAK_FAILURES), ids=list(UNNAMED_SOAK_FAILURES))
def test_an_unnamed_soak_failure_bisects_on_full_length_soak_watches_and_its_culprit_backs_off_into_live1(
    fails, group_fails
):
    fake = running_fake()
    while fake.worker is None or fake.worker.spec.load is not Load.SOAK:
        assert fake.progress()
    watch = fake.worker.spec
    values = {r.core: r.value for r in fake.state.cores}
    incidents, streak = fake.state.incidents, fake.state.resume_streak
    assert all(values.values()) and watch.cpus == ()
    UNNAMED_SOAK_FAILURES[fails](fake)
    flow = fake.state.flow
    assert (fake.state.lifecycle, flow.stage) == (Lifecycle.RUNNING, Stage.BISECT)
    assert (flow.bisect.entry, flow.bisect.quick) == (Stage.SOAK, False)
    assert {r.core: r.value for r in fake.state.cores} == values
    counted = (*incidents, Incident.CRASH) if fails == "a lost verdict at a dead boot" else incidents
    assert fake.state.incidents == counted
    assert fake.state.resume_streak == streak + (fails == "a dead boot")
    groups = [_next_spec(fake)]
    fake.deliver(Report(Group.PASS, watch.seconds))
    groups.append(_next_spec(fake))
    fake.deliver(Report(group_fails, watch.seconds))
    assert [dict(group.vector) for group in groups] == [{0: 0, 1: 0}, {0: values[0], 1: 0}]
    shape = (Stage.BISECT, Load.SOAK, watch.seconds, False, (), watch.plan_seed)
    assert {(g.stage, g.load, g.seconds, g.quick, g.cpus, g.plan_seed) for g in groups} == {shape}
    culprit, other = fake.state.core(0), fake.state.core(1)
    assert (culprit.value, culprit.fb, other.value) == (values[0] + 1, values[0], values[1])
    assert fake.state.incidents == counted
    assert _next_spec(fake).stage is Stage.LIVE1


@pytest.mark.req("SOAK.bisect", "L16.G4")
def test_a_dead_boot_in_soak_with_an_uncorrected_record_no_core_is_blamed_for_counts_an_incident_and_watches_again():
    fake = running_fake()
    while fake.worker is None or fake.worker.spec.load is not Load.SOAK:
        assert fake.progress()
    watch, incidents, streak = fake.worker.spec, fake.state.incidents, fake.state.resume_streak
    fake.crash(shared=True)
    fake.post(Resume(1))
    flow = fake.state.flow
    assert (fake.state.lifecycle, flow.stage, flow.bisect, flow.dirty) == (Lifecycle.RUNNING, Stage.SOAK, None, False)
    assert (fake.state.incidents, fake.state.resume_streak) == ((*incidents, Incident.CRASH), streak)
    again = _next_spec(fake)
    assert (again.stage, again.load, again.plan_seed) == (Stage.SOAK, Load.SOAK, watch.plan_seed)
    assert again.vector == watch.vector


@pytest.mark.req("SOAK.bisect.zero")
@pytest.mark.parametrize("fails", list(UNNAMED_SOAK_FAILURES), ids=list(UNNAMED_SOAK_FAILURES))
def test_an_unnamed_soak_failure_with_every_owned_core_at_0_pauses_as_stock_unstable(fails):
    fake = fresh(2, [0, 0], 1, max_offset=-20, k_1t=2)
    start(fake)
    while fake.worker is None or fake.worker.spec.load is not Load.SOAK:
        assert fake.progress()
    assert {r.value for r in fake.state.cores} == {0}
    UNNAMED_SOAK_FAILURES[fails](fake)
    assert (fake.state.lifecycle, fake.state.pause.reason) == (Lifecycle.PAUSED, PauseReason.STOCK_UNSTABLE)
    assert fake.state.flow.bisect is None


@pytest.mark.req("L18.d.4.4.memory", "TERMS.stock_unstable")
@pytest.mark.parametrize("fails", sorted(set(UNNAMED_SOAK_FAILURES) - {"an unblamed record"}))
@pytest.mark.parametrize("value", [-6, 0])
def test_an_unnamed_memory_failure_bisects_and_with_every_owned_core_at_0_pauses_as_stock_unstable(value, fails):
    fake = fresh(2, [value, value], 2, max_offset=-8, k_1t=1, k_2t=1, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.load is not Load.MEMORY:
        assert fake.progress()
    before = {r.core: r.value for r in fake.state.cores}
    UNNAMED_SOAK_FAILURES[fails](fake)
    lifecycle, flow, pause = fake.state.lifecycle, fake.state.flow, fake.state.pause
    assert {r.core: r.value for r in fake.state.cores} == before
    if value == 0:
        assert (lifecycle, flow.stage, flow.bisect) == (Lifecycle.PAUSED, Stage.MEMORY, None)
        said = "the memory load fails with every owned core at 0"
        assert (pause.reason, pause.detail) == (PauseReason.STOCK_UNSTABLE, said)
    else:
        assert (lifecycle, flow.stage, flow.bisect.entry) == (Lifecycle.RUNNING, Stage.BISECT, Stage.MEMORY)
        assert dict(flow.bisect.values) == before


@pytest.mark.req("TERMS.stock_unstable")
def test_a_crash_while_a_bisect_holds_every_owned_core_at_0_pauses_as_stock_unstable():
    fake = fresh(2, [-6, -6], 2, max_offset=-8, k_1t=1, k_2t=1, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not Stage.STEADY:
        assert fake.progress()
    fake.deliver(Report(Group.SILICON, 1.0))
    while fake.worker is None:
        assert fake.progress()
    assert dict(fake.worker.spec.vector) == {0: 0, 1: 0}
    before = {r.core: r.value for r in fake.state.cores}
    _dead_boot(fake)
    said = "the held values with every owned core at 0 crashed the machine"
    assert (fake.state.pause.reason, fake.state.pause.detail) == (PauseReason.STOCK_UNSTABLE, said)
    assert {r.core: r.value for r in fake.state.cores} == before


@pytest.mark.req("TERMS.stock_unstable")
def test_a_search_test_that_fails_at_0_pauses_as_stock_unstable_naming_its_core():
    fake = fresh(2, [0, -2], 1, max_offset=-5, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.value != 0:
        assert fake.progress()
    assert (fake.worker.spec.stage, fake.worker.spec.core) == (Stage.SEARCH, 0)
    fake.deliver(Report(Group.SILICON, 1.0))
    assert fake.state.pause == Pause(PauseReason.STOCK_UNSTABLE, "core 0 failed at its stock value", (0,))
    assert fake.state.core(0).value == 0


@pytest.mark.req("SOAK.bisect.one_off")
def test_a_soak_failure_whose_groups_and_exact_replay_all_pass_watches_soak_again_at_the_same_values():
    fake = running_fake()
    while fake.worker is None or fake.worker.spec.load is not Load.SOAK:
        assert fake.progress()
    watch = fake.worker.spec
    fake.deliver(Report(Group.SILICON, 1.0))
    while fake.state.flow.bisect is not None:
        assert fake.progress()
    assert (fake.state.flow.stage, fake.state.flow.dirty, fake.state.flow.one_off) == (
        Stage.SOAK,
        False,
        (Stage.SOAK, watch.vector),
    )
    again = _next_spec(fake)
    assert (again.stage, again.load, again.plan_seed) == (Stage.SOAK, Load.SOAK, watch.plan_seed)
    assert again.vector == watch.vector
    run_to_rest(fake, 1000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert tuple((r.core, r.value) for r in fake.db.cores) == watch.vector


@pytest.mark.req("T22.F11")
def test_a_machine_check_at_stock_then_an_unblamed_crash_pause_naming_each_kind_with_its_own_count():
    fake = fresh(2, [-12, 0], 1, max_offset=-20, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not Stage.LIVE1 or fake.worker.spec.core != 0:
        assert fake.progress()
    assert dict(fake.worker.spec.vector)[1] == 0
    fake.deliver(Report(Group.PASS, 1.0, evidence=(Evidence(1, True),)))
    while fake.worker is None:
        assert fake.progress()
    fake.crash(shared=True)
    fake.post(Resume(1))
    assert (fake.state.lifecycle, fake.state.pause.reason) == (Lifecycle.PAUSED, PauseReason.INCIDENTS)
    assert fake.state.pause.detail == "1 crash nobody could be blamed for, 1 machine check at a stock value"
    assert fake.state.incidents == (Incident.STOCK_MACHINE_CHECK, Incident.CRASH)


@pytest.mark.req("T22.F11", "K19")
@pytest.mark.parametrize(
    ("stored", "named"), [(Incident.UNRECORDED, "1 stored without its kind"), (Incident.SOAK_FAILURE, "1 soak failure")]
)
def test_an_incident_an_earlier_build_stored_is_named_so_beside_a_new_crash(stored, named):
    fake = running_fake()
    fake.crash(shared=True)
    fake.db = replace(fake.db, incidents=(stored,))
    fake.post(Resume(1))
    assert (fake.state.lifecycle, fake.state.pause.reason) == (Lifecycle.PAUSED, PauseReason.INCIDENTS)
    assert fake.state.pause.detail == f"1 crash nobody could be blamed for, {named}"


@pytest.mark.req("L18.d.4.5")
def test_a_crash_that_leaves_a_machine_check_on_a_stock_core_counts_one_incident():
    fake = fresh(2, [-12, 0], 1, max_offset=-20, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.load is not Load.HOT:
        assert fake.progress()
    assert dict(fake.worker.spec.vector)[1] == 0
    fake.crash(evidence=(Evidence(1, False),))
    fake.post(Resume(1))
    assert (fake.state.incidents, fake.state.resume_streak) == ((Incident.STOCK_MACHINE_CHECK,), 1)


@pytest.mark.req("L07.G3")
@pytest.mark.parametrize(("edges", "backed", "incidents"), [([-12, -6], True, 0), ([-12, 0], False, 1)])
def test_a_record_about_another_core_in_live1_backs_it_off_and_requeues_it_or_counts_an_incident_at_0(
    edges, backed, incidents
):
    fake = fresh(2, edges, 1, max_offset=-20, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not Stage.LIVE1 or fake.worker.spec.core != 0:
        assert fake.progress()
    value = dict(fake.worker.spec.vector)[1]
    fake.deliver(Report(Group.PASS, 1.0, evidence=(Evidence(1, True),)))
    flow = fake.state.flow
    assert (fake.state.core(1).value > value, 1 in flow.live1.requeue, flow.dirty) == (backed, backed, backed)
    assert fake.state.incidents == (Incident.STOCK_MACHINE_CHECK,) * incidents


@pytest.mark.req("L09.G3")
def test_a_record_about_a_core_at_0_in_a_1t_bisect_slot_counts_an_incident_and_runs_the_slot_again():
    fake = fresh(3, [-12, -6, -8], 1, max_offset=-20, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not Stage.LIVE1:
        assert fake.progress()
    fake.crash()
    fake.post(Resume(1))
    while fake.worker is None:
        assert fake.progress()
    slot = fake.worker.spec
    assert (slot.stage, slot.load) == (Stage.BISECT, Load.ONE_T)
    at_zero = next(core for core, value in slot.vector if value == 0 and core != slot.core)
    run, incidents = fake.state.flow.bisect, fake.state.incidents
    fake.deliver(Report(Group.PASS, 1.0, evidence=(Evidence(at_zero, True),)))
    while fake.worker is None:
        assert fake.progress()
    assert (fake.state.incidents, fake.state.flow.bisect) == ((*incidents, Incident.STOCK_MACHINE_CHECK), run)
    assert (fake.worker.spec.stage, fake.worker.spec.vector) == (Stage.BISECT, slot.vector)


@pytest.mark.req("L16.G3")
def test_evidence_in_soak_backs_the_core_off_and_sends_the_profile_through_live1_instead_of_soaking_again():
    fake = running_fake()
    while fake.worker is None or fake.worker.spec.load is not Load.SOAK:
        assert fake.progress()
    core, value = next((core, value) for core, value in fake.worker.spec.vector if value != 0)
    fake.deliver(Report(Group.PASS, 1.0, evidence=(Evidence(core, True),)))
    while fake.worker is None:
        assert fake.progress()
    assert fake.worker.spec.stage is Stage.LIVE1
    assert {r.core: r.value for r in fake.state.cores}[core] > value


@pytest.mark.req("T25.start")
def test_a_start_at_minus_1_is_accepted_and_a_core_given_no_start_has_none():
    assert config_problem(replace(CFG, starts=((0, -1),)), (-50, 10)) is None
    fake = fresh(2, [-12, -6], 1, max_offset=-20, k_1t=2, starts=((0, -10),))
    start(fake)
    assert (fake.state.core(0).start, fake.state.core(1).start) == (-10, 0)


@pytest.mark.req("T25.start", "D20")
def test_a_core_given_a_start_tests_it_first_and_a_failed_start_walks_again_from_0_above_it():
    fake = fresh(2, [-12, -6], 1, max_offset=-20, k_1t=2, wait_between_cores_s=0.0, starts=((0, -10), (1, -8)))
    start(fake)
    first: dict[int, int] = {}
    while len(first) < 2:
        while fake.worker is None:
            assert fake.progress()
        first.setdefault(fake.worker.spec.core, fake.worker.spec.value)
        fake.deliver()
    assert first == {0: -10, 1: -8}
    assert fake.state.core(1).fb == -8
    run_to_rest(fake, 4000)
    assert {r.core: r.value for r in fake.state.cores} == {0: -12, 1: -6}


SHAPED = (("bios", "A"), ("curve_shaper", "Min 0/0/0, Low -30/-27/-12"))


def completed(session_id: int, values: tuple[tuple[int, int], ...], setup=SHAPED, power=()) -> Stored:
    cores = tuple(CoreRecord(core, Phase.PROVEN, value) for core, value in values)
    return Stored(
        session_id, "completed", CFG, 0, tuple((core, 0) for core, _ in values), cores, None, power=power, setup=setup
    )


def started_from(
    sessions, cfg: MachineConfig = CFG, unread: str | None = None, power=()
) -> tuple[dict[int, int], list[str]]:
    world = replace(LAYOUT, setup=SHAPED, completed=sessions, completed_unread=unread, power=power)
    result = transition(SessionState(), Start(cfg, 9, 0, True), world)
    said = [effect.text for effect in result.effects if type(effect).__name__ == "Announce" and effect.kind == "starts"]
    return {r.core: r.start for r in result.state.cores}, said


@pytest.mark.req("U18", "L04.a.hint", "Q4.hint")
@pytest.mark.parametrize(
    "newer",
    [(("bios", "B"), SHAPED[1]), (SHAPED[0], ("curve_shaper", "Min 0/0/0, Low -25/-27/-12"))],
    ids=["setup", "shaper"],
)
def test_a_start_takes_the_final_values_of_the_newest_completed_session_with_this_setup_and_shaper(newer):
    recorded_only = (*SHAPED, ("python", "3.13.0"))
    starts, said = started_from(
        (
            completed(8, ((0, -3), (1, -2)), newer),
            completed(7, ((0, -12), (1, -6)), recorded_only),
            completed(6, ((0, -15), (1, -9))),
        )
    )
    assert starts == {0: -12, 1: -6}
    assert said == ["from session 7's values"]


SAVER = (("EPP", "power"), ("governor", "powersave"))
FULL = (("EPP", "performance"), ("governor", "performance"))


@pytest.mark.req("U18", "L04.a.hint")
@pytest.mark.parametrize(("now", "taken"), [(FULL, 7), (SAVER, 8)], ids=["full-power", "power-saver"])
def test_a_start_takes_its_hint_only_from_a_session_completed_under_the_same_power_state(now, taken):
    sessions = (completed(8, ((0, -14), (1, -9)), power=SAVER), completed(7, ((0, -6), (1, -3)), power=FULL))
    starts, said = started_from(sessions, power=now)
    source = next(st for st in sessions if st.session_id == taken)
    assert starts == {r.core: r.value for r in source.cores}
    assert said[0].startswith(f"from session {taken}'s values")


@pytest.mark.req("U18", "Q4.hint")
def test_a_session_completed_under_another_power_state_leaves_every_core_at_0():
    starts, said = started_from((completed(8, ((0, -14), (1, -9)), power=SAVER),), power=FULL)
    assert starts == {0: 0, 1: 0}
    assert said == ["every core from 0"]


@pytest.mark.req("L04.a.hint", "Q4.hint")
@pytest.mark.parametrize(("final", "start"), [(0, 0), (-21, 0), (-20, -20), (-1, -1)])
def test_a_final_value_at_0_or_past_the_deepest_offset_gives_that_core_no_hint(final, start):
    starts, said = started_from((completed(7, ((0, final), (1, -6), (5, -4))),))
    assert starts == {0: start, 1: -6}
    assert said == ["from session 7's values"]


@pytest.mark.req("U18", "Q4.hint")
@pytest.mark.parametrize(
    ("sessions", "unread", "why"),
    [
        (
            (completed(7, ((0, -12), (1, -6)), (("bios", "B"),)),),
            None,
            "every core from 0",
        ),
        ((completed(7, ((0, 0), (1, -30))),), None, "every core from 0"),
        (
            (),
            "session 4 could not be read: KeyError('setup')",
            "every core from 0; session 4 could not be read: KeyError('setup')",
        ),
    ],
    ids=["no-match", "no-value", "unread"],
)
def test_with_no_hint_every_core_starts_from_0_and_the_start_says_why(sessions, unread, why):
    starts, said = started_from(sessions, unread=unread)
    assert starts == {0: 0, 1: 0}
    assert said == [why]


@pytest.mark.req("Q4.hint", "T25.start")
def test_starts_named_in_the_configuration_win_over_a_hint():
    starts, said = started_from((completed(7, ((0, -12), (1, -6))),), cfg=replace(CFG, starts=((0, -10),)))
    assert starts == {0: -10, 1: 0}
    assert said == ["from the configuration's values"]


@pytest.mark.req("L18.d.4.3a", "ALLCORE.bisect.replay")
@pytest.mark.parametrize("stage", [Stage.STEADY, Stage.TRANSIENT])
def test_the_lost_verdict_of_an_all_core_test_is_one_fail_of_that_test_bisected_by_replaying_it(stage):
    fake = fresh(2, [-6, -6], 2, max_offset=-8, k_1t=1, k_2t=1, wait_between_cores_s=0.0, transient_window_s=2.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not stage:
        assert fake.progress()
    failed = fake.worker.spec
    before = {r.core: r.value for r in fake.state.cores}
    fake.faults.fail_commits = 1
    fake.deliver(Report(Group.SILICON, 1.0))
    assert fake.state.pause.reason is PauseReason.DATABASE
    fake.crash()
    fake.post(Resume(1))
    flow = fake.state.flow
    assert (fake.state.lifecycle, flow.stage, flow.bisect.quick) == (Lifecycle.RUNNING, Stage.BISECT, False)
    assert {r.core: r.value for r in fake.state.cores} == before
    slots = []
    while len(slots) < 2:
        if fake.worker is not None:
            slots.append(fake.worker.spec)
        assert fake.progress()
    group = slots[1]
    assert (dict(group.vector), group.load, group.seconds, group.quick) == (
        {0: before[0], 1: 0},
        failed.load,
        failed.seconds,
        False,
    )


@pytest.mark.req("C10", "D34", "TERMS.allcore_baseline", "L08.d.after", "L20.d.allcore", "L22.d.allcore")
@pytest.mark.parametrize("report", [Report(Group.THERMAL, 5.0), Report(Group.APPARATUS, 1.0, detail="tool died")])
def test_an_all_core_test_that_ends_without_a_verdict_sends_every_owned_core_back_to_baseline(report):
    fake = running_fake()
    while fake.worker is None or fake.worker.spec.load not in ALLCORE_LOADS:
        assert fake.progress()
    assert any(value != 0 for _, value in fake.worker.spec.vector)
    fake.deliver(report)
    assert fake.state.lifecycle is Lifecycle.RUNNING
    assert {core: fake.co[core] for core, _ in fake.state.baseline} == dict(fake.state.baseline)


@pytest.mark.req("T22.F6")
@pytest.mark.parametrize(
    ("config", "world", "acknowledged", "says"),
    [
        (CFG, replace(LAYOUT, preflight_refusal="the kernel log cannot be read"), True, "kernel log"),
        (replace(CFG, mode=Mode.SHAPER), LAYOUT, True, "not built yet"),
        (replace(CFG, method=Method.ALTERNATE), LAYOUT, True, "one"),
        (replace(CFG, selected=(0, 1, 5)), LAYOUT, True, "core map"),
        (CFG, replace(LAYOUT, bios_co=((0, 0), (1, None))), True, "the CO of cores [1] could not be read at Start"),
        (CFG, replace(LAYOUT, bios_co=((0, -10), (1, -10))), False, "Run again with --acknowledge to start."),
        (replace(CFG, fine_step=0), LAYOUT, True, "fine_step 0 is below 1"),
        (replace(CFG, k_1t=0, test_seconds_1t=0.5), LAYOUT, True, "k_1t 0 is below 1; test_seconds_1t 0.5 is"),
        (replace(CFG, wait_between_cores_s=-1.0), LAYOUT, True, "wait_between_cores_s -1.0 is below 0.0"),
        (replace(CFG, fine_step=3, coarse_step=2), LAYOUT, True, "fine_step 3 is above coarse_step 2"),
        (CFG, replace(LAYOUT, co_range=None), True, "CO range is unknown"),
        (CFG, replace(LAYOUT, held_session=(4, "paused")), True, "Session 4 is paused: Resume or Abort it first."),
        (replace(CFG, max_offset=-51), LAYOUT, True, "max_offset -51 is outside -50..-1"),
        (replace(CFG, max_offset=0), LAYOUT, True, "max_offset 0 is outside -50..-1"),
        (replace(CFG, max_offset=-2, fine_step=3, coarse_step=3), LAYOUT, True, "outside -50..-3"),
        (replace(CFG, cool_min_s=10.0, cool_cap_s=5.0), LAYOUT, True, "cool_min_s 10.0 is above cool_cap_s 5.0"),
        (replace(CFG, stage_seconds=(("burst", 1.0), ("warm", 1.0))), LAYOUT, True, "burst, idle, warm once each"),
        (replace(CFG, stage_seconds=(("burst", 1.0), ("burst", 1.0), ("idle", 1.0))), LAYOUT, True, "once each"),
        (replace(CFG, stage_seconds=(("burst", 1.0), ("warm", 0.0), ("idle", 1.0))), LAYOUT, True, "each above 0"),
        (replace(CFG, starts=((5, -3),)), LAYOUT, True, "starts must name each selected core at most once"),
        (replace(CFG, starts=((0, -3), (0, -4))), LAYOUT, True, "at most once: [(0, -3), (0, -4)]"),
        (replace(CFG, starts=((0, -21),)), LAYOUT, True, "a start must be within -20..-1: core 0 at -21"),
        (replace(CFG, starts=((1, 0),)), LAYOUT, True, "a start must be within -20..-1: core 1 at 0"),
    ],
)
@pytest.mark.req("C16", "D82", "E6.B0", "L01.1", "L01.11", "L01.15.cli", "T25.start")
def test_start_is_refused_naming_the_first_gate_that_fails(config, world, acknowledged, says):
    assert says in refusal(SessionState(), Start(config, 1, 0, acknowledged), world)


NUMBERS = [name for name, floor in KNOB_FLOOR.items() if type(floor) is float]


@pytest.mark.req("E6.B0")
@pytest.mark.parametrize("value", [math.nan, math.inf])
def test_a_setting_that_is_no_finite_number_is_refused_whichever_it_is(value):
    def problem(**given):
        return config_problem(replace(CFG, **given), (-50, 10))

    assert "thermal_limit_c" in NUMBERS
    assert {name: problem(**{name: value}) for name in NUMBERS} == {
        name: f"{name} {value} is no finite number" for name in NUMBERS
    }
    assert problem(thermal_limit_c=value, soak_seconds=value) == (
        f"soak_seconds {value} is no finite number; thermal_limit_c {value} is no finite number"
    )
    loads = (("burst", 1.0), ("warm", value), ("idle", 1.0))
    assert problem(stage_seconds=loads) == f"warm {value} is no finite number"


def test_every_numeric_knob_but_the_offset_has_a_floor_and_the_defaults_pass_it():
    numeric = {f.name for f in fields(MachineConfig) if f.type in ("int", "float")}
    assert set(KNOB_FLOOR) == numeric - {"max_offset"}
    assert config_problem(MachineConfig(Mode.CO, Method.SEQUENTIAL, (0,)), (-50, 10)) is None
    assert config_problem(replace(CFG, max_offset=-50, fine_step=1), (-50, 10)) is None


@pytest.mark.req("K4")
def test_a_stored_configuration_outside_its_ranges_is_not_resumed_or_validated():
    fake = running_fake()
    bad = replace(stored(fake.state), status="paused", config=replace(CFG, coarse_step=0))
    world = replace(fake.world(), stored=bad)
    assert refusal(SessionState(), Resume(bad.session_id), world) == (
        f"coarse_step 0 is below 1; abort session {bad.session_id} and start a new one"
    )
    done = replace(bad, status="completed")
    assert "coarse_step 0 is below 1; start a new session" in refusal(
        SessionState(), ValidateProfile(done.session_id), replace(world, stored=done)
    )


@pytest.mark.req("L01.c.ack")
def test_start_with_a_bios_co_runs_once_acknowledged_and_logs_what_was_acknowledged():
    world = replace(LAYOUT, bios_co=((0, -10), (1, -10)))
    result = transition(SessionState(), Start(CFG, 1, 0, acknowledged=True), world)
    assert result.state.lifecycle is Lifecycle.RUNNING
    said = [(effect.kind, effect.text) for effect in result.effects if type(effect).__name__ == "Announce"]
    assert (
        "acknowledged",
        "CO already set on the 2 tuned cores (-10); the tuner replaces it until the next reboot.",
    ) in said
    plain = transition(SessionState(), Start(CFG, 1, 0, acknowledged=True), LAYOUT)
    assert [effect.kind for effect in plain.effects if type(effect).__name__ == "Announce"] == ["started", "starts"]


@pytest.mark.req("L01.2")
def test_start_is_refused_while_a_session_is_held():
    fake = running_fake()
    assert "held" in refusal(fake.state, Start(fake.config, 2, 0, True))


@pytest.mark.req("EVENTS.user.resume_running")
def test_resume_is_refused_while_running_and_for_another_session_while_paused():
    fake = running_fake()
    by_the_user = Pause(PauseReason.USER, "user")
    pausing = replace(fake.state, lifecycle=Lifecycle.PAUSING, slot=InFlight(2, SPEC), pause=by_the_user)
    assert "running" in refusal(fake.state, Resume(1))
    assert "running" in refusal(pausing, Resume(1))
    fake.post(PauseRequest())
    assert fake.state.lifecycle is Lifecycle.PAUSED
    assert "abort it" in refusal(fake.state, Resume(9))
    assert "abort it" in refusal(replace(fake.state, pause=Pause(PauseReason.DATABASE, "disk full")), Resume(9))


@pytest.mark.parametrize(
    ("status", "says"),
    [
        ("completed", "Validate Profile"),
        ("quarantined", "resume it with --reengage"),
        ("superseded", "cannot be resumed"),
    ],
)
@pytest.mark.req("EVENTS.user.superseded", "L17.h", "L24.l24b.terminal")
def test_resume_is_refused_for_a_stored_session_that_cannot_continue(status, says):
    fake = running_fake()
    row = replace(stored(fake.state), status=status)
    assert says in refusal(SessionState(), Resume(1), replace(LAYOUT, stored=row))


@pytest.mark.req("L01.a", "L18.d.1", "ORDER.refuse")
def test_resume_is_refused_for_a_session_that_is_not_stored_or_fails_a_gate_or_its_order():
    fake = running_fake()
    row = stored(fake.state)
    assert "not stored" in refusal(SessionState(), Resume(1))
    assert "not stored" in refusal(SessionState(), Resume(2), replace(LAYOUT, stored=row))
    assert "boot" in refusal(SessionState(), Resume(1), replace(LAYOUT, stored=row, preflight_refusal="no boot id"))
    alternate = replace(row, config=replace(row.config, method=Method.ALTERNATE))
    assert "abort session 1" in refusal(SessionState(), Resume(1), replace(LAYOUT, stored=alternate))


@pytest.mark.req("L23.a")
def test_a_close_journals_what_it_sends_back_only_while_the_database_takes_it():
    fake = running_fake()
    fake.post(PauseRequest())
    refused = replace(fake.state, pause=Pause(PauseReason.DATABASE, "disk full"))
    ends = [transition(paused, Close(), fake.world()).effects for paused in (fake.state, refused)]
    assert [effect.journal for effects in ends for effect in effects if isinstance(effect, RevertAll)] == [True, False]


@pytest.mark.req("L19.G8")
def test_pause_and_abort_are_refused_when_there_is_nothing_to_act_on():
    assert "nothing is running" in refusal(SessionState(), PauseRequest())
    assert "nothing to abort" in refusal(SessionState(), Abort())
    fake = running_fake()
    fake.post(PauseRequest())
    assert "already paused" in refusal(fake.state, PauseRequest())


@pytest.mark.req("D21", "EVENTS.machine.paused_smu", "EVENTS.machine.tokens", "L23.G1_G7")
def test_late_or_stale_machine_events_are_dropped_without_effects():
    fake = running_fake()
    dropped(fake.state, WorkerReported(fake.state.slot.token, Report(Group.PASS, 1.0)))
    dropped(fake.state, ContinuationDue(999))
    dropped(SessionState(), ContinuationDue(1))
    dropped(SessionState(), WorkerReported(1, Report(Group.PASS, 1.0)))
    fake.fire()
    dropped(fake.state, WorkerReported(999, Report(Group.PASS, 1.0)))
    late = CrashEvidenceRead(Resume(1), dirty_end=True, same_boot=False, was_running=True)
    assert refusal(fake.state, late, fake.world()) == "the session is running"
    dropped(SessionState(), SmuRefused(0, -5, "late"))
    fake.post(PauseRequest())
    fake.deliver()
    dropped(fake.state, SmuRefused(0, -5, "late"))


@pytest.mark.req("VERDICT.45")
def test_a_co_that_did_not_hold_is_taken_only_for_the_test_in_flight_and_pauses_owing_it():
    refused = CoNotHeld(1, PauseReason.OUTSIDE_WRITE, "core 0 -5 to 0", (0,), ())
    dropped(SessionState(), refused)
    fake = running_fake()
    fake.fire()
    in_flight = fake.state.slot
    assert isinstance(in_flight, InFlight)
    dropped(fake.state, replace(refused, token=in_flight.token + 1))
    result = transition(fake.state, replace(refused, token=in_flight.token), LAYOUT)
    assert (result.state.lifecycle, result.state.slot) == (Lifecycle.PAUSED, None)
    assert result.state.pause == Pause(PauseReason.OUTSIDE_WRITE, "core 0 -5 to 0", (0,))
    assert result.state.flow.owed == in_flight.spec.core
    assert not any(record.in_test for record in result.state.cores)
    assert [type(effect).__name__ for effect in result.effects if type(effect).__name__ == "StartWorker"] == []
    assert not any(effect.kind == "record_unjudged" for effect in result.effects if isinstance(effect, Announce))


@pytest.mark.req("VERDICT.44")
def test_a_machine_check_of_a_test_whose_co_did_not_hold_is_noted_unjudged_and_moves_no_bound():
    fake = running_fake()
    fake.fire()
    in_flight = fake.state.slot
    seen = (Evidence(0, False), Evidence(1, True, -3))
    result = transition(
        fake.state, CoNotHeld(in_flight.token, PauseReason.OUTSIDE_WRITE, "core 0 -5 to 0", (0,), seen), LAYOUT
    )
    assert [effect.text for effect in result.effects if isinstance(effect, Announce) and effect.kind != "paused"] == [
        "core 0's uncorrected machine check with no charge is not judged: the CO did not hold while its test ran",
        "core 1's corrected machine check charged to -3 is not judged: the CO did not hold while its test ran",
    ]
    assert [(record.fb, record.crash_count) for record in result.state.cores] == [
        (record.fb, record.crash_count) for record in fake.state.cores
    ]
    assert result.state.incidents == fake.state.incidents


def test_an_unknown_event_is_a_programming_error():
    with pytest.raises(TypeError):
        transition(SessionState(), object(), LAYOUT)


@pytest.mark.req("L23.G11_G13", "L23.c")
def test_a_database_failure_while_already_failed_or_idle_changes_nothing():
    fake = running_fake()
    fake.faults.fail_commits = 1
    fake.fire()
    assert fake.state.pause.reason is PauseReason.DATABASE
    dropped(fake.state, DatabaseFailed("again"))
    result = transition(SessionState(), DatabaseFailed("disk full"), LAYOUT)
    assert result.state == SessionState() and "disk full" in result.effects[0].text
    after = transition(fake.state, InternalError("bug while failed"), LAYOUT)
    assert after.state == fake.state and after.effects[0].kind == "internal_error"


@pytest.mark.req("L23.a", "L23.unstored")
def test_a_database_failure_sends_a_running_session_back_and_one_at_rest_only_when_its_end_was_not_stored():
    fake = running_fake()
    failed = transition(fake.state, DatabaseFailed("disk full"), fake.world())
    assert failed.state.pause == Pause(PauseReason.DATABASE, "disk full")
    known, unstored = (
        transition(failed.state, DatabaseFailed("still full", unstored=end), fake.world()) for end in (False, True)
    )
    reverts = [[e.journal for e in result.effects if isinstance(e, RevertAll)] for result in (failed, known, unstored)]
    assert reverts == [[False], [], [False]]


@pytest.mark.req("G13", "L01.G13", "VERDICT.38")
def test_an_internal_error_pauses_a_held_session_and_is_only_announced_when_idle():
    fake = running_fake()
    fake.post(InternalError("bug"))
    assert fake.state.pause.reason is PauseReason.INTERNAL
    assert fake.co == {0: 0, 1: 0}
    result = transition(SessionState(), InternalError("bug"), LAYOUT)
    assert result.state == SessionState() and result.effects[0].kind == "internal_error"


@pytest.mark.parametrize("ran", [False, True])
def test_a_close_with_no_session_held_closes_the_database_and_nothing_else(ran):
    fake = running_fake()
    state = SessionState(next_token=7)
    if ran:
        run_to_rest(fake, 4000)
        assert fake.state.lifecycle is Lifecycle.COMPLETED
        state = fake.state
    result = transition(state, Close(), LAYOUT)
    assert (result.state, result.effects) == (SessionState(next_token=state.next_token), (CloseDb(),))


def test_only_a_session_can_be_stored():
    with pytest.raises(ValueError):
        stored(SessionState())


@pytest.mark.req("K7", "L04.d.pick", "L19.d.waiting")
def test_a_pause_during_the_wait_between_cores_keeps_the_picked_core_owed():
    fake = fresh(2, [-12, -6], 1, max_offset=-20, k_1t=2, wait_between_cores_s=15.0)
    start(fake)
    fake.fire()
    fake.deliver()
    fake.fire()
    assert isinstance(fake.state.slot, Waiting) and fake.state.slot.picked == 1
    fake.post(PauseRequest())
    assert fake.state.flow.owed == 1
    fake.post(Resume(1))
    fake.fire()
    assert fake.worker is None
    fake.fire()
    assert fake.worker.spec.core == 1


@pytest.mark.req("D2", "G3.held", "L08.G3", "TERMS.owned_co")
def test_a_machine_check_on_a_core_the_session_does_not_own_pauses_naming_it():
    fake = fresh(2, [-12, -6], 1, max_offset=-20, k_1t=2)
    fake.config = replace(fake.config, selected=(0,))
    start(fake)
    fake.fire()
    fake.deliver(Report(Group.PASS, 60.0, evidence=(Evidence(1, False),)))
    assert fake.state.pause.reason is PauseReason.HELD_KNOB
    assert fake.state.pause.cores == (1,)


def test_a_machine_check_found_at_resume_and_charged_to_stock_pauses_as_stock_unstable():
    fake = running_fake()
    fake.post(PauseRequest())
    resuming = replace(fake.state, pause=Pause(PauseReason.USER, "paused by the user"))
    read = CrashEvidenceRead(Resume(1), False, True, False, evidence=(Evidence(1, True, 0),), co_now=((0, 0), (1, 0)))
    result = transition(resuming, read, LAYOUT)
    assert result.state.pause.reason is PauseReason.STOCK_UNSTABLE


@pytest.mark.req("CR.1", "L01.9", "L31.2")
def test_a_capped_power_state_is_the_session_s_range_and_tests_run_in_it():
    capped = (("boost", "1"), ("platform profile", "power-saver"), ("scaling maximum MHz", "4300"))
    fake = fresh(2, [-12, -6], 1, max_offset=-20, k_1t=2)
    fake.power = capped
    start(fake)
    assert fake.db.power == capped
    fake.fire()
    assert fake.state.pause is None
    assert fake.worker is not None


@pytest.mark.req("D69", "L31.2a")
def test_a_power_state_change_between_tests_pauses_naming_it_and_restoring_it_lets_a_resume_continue():
    fake = running_fake()
    assert fake.db.power == fake.power
    recorded = fake.power
    fake.power = (("platform profile", "power-saver"),)
    fake.fire()
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    assert fake.state.pause.detail == "power profile balanced to power-saver. Put it back and Resume."
    assert fake.worker is None
    fake.post(Resume(1))
    while fake.worker is None and fake.progress():
        pass
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    fake.power = recorded
    fake.post(Resume(1))
    while fake.worker is None:
        assert fake.progress()
    assert fake.state.pause is None


@pytest.mark.req("L31.5")
def test_a_test_at_or_past_a_fail_bound_is_never_started():
    from corecycler.tuner.machine.session import _start_test

    fake = running_fake()
    waiting = fake.state
    fake.fire()
    spec = fake.state.slot.spec
    bounded = waiting.with_core(replace(waiting.core(spec.core), fb=spec.value))
    result = _start_test(bounded, waiting.flow, spec, fake.world())
    assert result.state.pause.reason is PauseReason.INTERNAL
    assert (
        f"core {spec.core} would run at {spec.value}, outside -20..0 or at or past its fail bound {spec.value}"
        in result.state.pause.detail
    )
    assert not any(type(effect).__name__ == "StartWorker" for effect in result.effects)
    deep = replace(spec, value=-21, vector=tuple((core, -21 if core == spec.core else v) for core, v in spec.vector))
    beyond = _start_test(waiting, waiting.flow, deep, fake.world())
    assert beyond.state.pause.reason is PauseReason.INTERNAL
    assert f"core {spec.core} would run at -21, outside -20..0" in beyond.state.pause.detail
    stock = replace(spec, value=0, vector=tuple((core, 0) for core, _ in spec.vector))
    assert _start_test(bounded, waiting.flow, stock, fake.world()).state.pause is None


@pytest.mark.req("L18.d.2", "U53")
def test_a_resume_over_a_changed_power_state_pauses_before_any_test_and_keeps_the_turn():
    fake = running_fake()
    fake.power = (("platform profile", "power-saver"),)
    fake.fire()
    paused = fake.state
    fake.post(Resume(1))
    while fake.progress():
        pass
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    assert fake.state.pause.detail.endswith(" to power-saver. Put it back and Resume.")
    assert fake.state.flow == paused.flow
    assert fake.worker is None


@pytest.mark.req("L24.l24a.unread")
@pytest.mark.parametrize(
    ("now", "said"),
    [
        ({"memory_clocks": "fclk 2000 MHz"}, "memory clocks (unreadable until now). Continue or Restart."),
        (
            {"memory_clocks": "fclk 2000 MHz", "bios": "B"},
            "BIOS A to B, memory clocks (unreadable until now). Put it back and Resume, or Continue or Restart.",
        ),
    ],
    ids=["alone", "beside another change"],
)
def test_a_fact_that_reads_for_the_first_time_is_named_so_and_nothing_is_to_be_put_back(now, said):
    fake = running_fake()
    fake.state = replace(
        fake.state, setup=(("bios", "A"), ("memory_clocks", "unreadable: the PM table gave no values"))
    )
    fake.setup = tuple(sorted({"bios": "A", **now}.items()))
    fake.fire()
    assert (fake.state.pause.reason, fake.state.pause.detail) == (PauseReason.SETUP_CHANGED, said)


@pytest.mark.req("INV.L24", "L18.d.8.setup", "L24.a", "L24.l24a.read", "VERDICT.35")
def test_a_setup_changed_while_paused_pauses_the_resume_and_putting_it_back_lets_it_continue():
    fake = running_fake()
    assert fake.db.setup == fake.setup
    recorded = fake.setup
    fake.post(PauseRequest())
    while fake.state.lifecycle is not Lifecycle.PAUSED:
        assert fake.progress()
    fake.setup = (("bios", "B"),)
    fake.post(Resume(1))
    while fake.worker is None and fake.progress():
        pass
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    assert fake.state.pause.detail == "BIOS A to B. Put it back and Resume, or Continue or Restart."
    assert fake.worker is None
    fake.setup = recorded
    fake.post(Resume(1))
    while fake.worker is None:
        assert fake.progress()
    assert fake.state.pause is None


def paused_on_a_new_setup():
    fake = running_fake()
    fake.post(PauseRequest())
    while fake.state.lifecycle is not Lifecycle.PAUSED:
        assert fake.progress()
    fake.setup = (("bios", "B"),)
    fake.post(Resume(1))
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    return fake


@pytest.mark.req("VERDICT.46", "L24.l24b.continue")
def test_a_continue_over_a_value_another_program_wrote_asks_and_goes_on_only_once_acknowledged():
    fake = paused_on_a_new_setup()
    world = replace(fake.world(), outside=((0, -12, -3),))
    asked = transition(fake.state, ContinueOnSetup(2), world)
    question = "Another program wrote core 0 (-3, was -12); the tuner writes its own value again."
    assert (asked.refused, asked.asks, asked.state) == (ASK_ON, (question,), fake.state)
    told = transition(fake.state, ContinueOnSetup(2, acknowledged=True), world)
    assert (told.refused, told.state.session_id) == (None, 2)
    assert f"acknowledged: {question}" in [f"{e.kind}: {e.text}" for e in told.effects if isinstance(e, Announce)]


@pytest.mark.req("G12", "L24.d.continue", "L24.l24b.continue")
def test_continue_carries_the_session_into_a_child_under_the_new_setup_and_supersedes_the_parent():
    fake = paused_on_a_new_setup()
    parent = fake.state
    result = transition(parent, ContinueOnSetup(2), fake.world())
    child = result.state
    assert (child.session_id, child.lifecycle, child.setup) == (2, Lifecycle.RUNNING, (("bios", "B"),))
    assert (child.flow.stage, child.baseline) == (Stage.SEARCH, parent.baseline)
    [supersede] = [effect for effect in result.effects if isinstance(effect, Supersede)]
    assert (supersede.parent.session_id, supersede.parent.status, supersede.origin) == (1, "superseded", "continue")
    assert supersede.child.session_id == 2
    assert result.effects[0] is supersede


def paused_on_a_new_setup_in(stage, start_setup=(("bios", "A"),), setup=(("bios", "B"),), **world):
    fake = fresh(2, [-6, -3], 2, max_offset=-8, k_1t=1, k_2t=1, wait_between_cores_s=0.0, transient_window_s=600.0)
    for name, value in world.items():
        setattr(fake, name, value)
    fake.setup = start_setup
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not stage:
        assert fake.progress()
    fake.post(PauseRequest())
    while fake.state.lifecycle is not Lifecycle.PAUSED:
        assert fake.progress()
    fake.setup = setup
    fake.post(Resume(1))
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    return fake


@pytest.mark.req("ALLCORE.continue")
def test_a_child_continued_from_the_all_core_stages_re_enters_steady_with_the_margin_over_its_floors():
    fake = paused_on_a_new_setup_in(Stage.TRANSIENT, KERNEL_K1, KERNEL_K2)
    floors = dict(fake.state.flow.allcore.floors)
    parent = fake.state.with_core(replace(fake.state.core(0), value=floors[0] + 1))
    parent = parent.with_core(replace(parent.core(1), value=0))
    moved = replace(parent.flow.allcore, frozen=(1,), rounds=2, t_idx=1, t_clean=30.0)
    parent = replace(parent, flow=replace(parent.flow, allcore=moved))
    child = transition(parent, ContinueOnSetup(2), fake.world()).state
    assert child.flow.stage is Stage.STEADY
    assert {r.core: r.value for r in child.cores} == {0: floors[0] + 3, 1: 0}
    cursor = child.flow.allcore
    assert (cursor.floors, cursor.frozen, cursor.rounds, cursor.tightened, cursor.t_idx, cursor.t_clean) == (
        parent.flow.allcore.floors,
        (1,),
        0,
        False,
        0,
        0.0,
    )
    assert child.slot.token >= parent.next_token
    assert child.next_token > child.slot.token
    said = [
        effect.text
        for effect in transition(parent, ContinueOnSetup(2), fake.world()).effects
        if type(effect).__name__ == "Announce"
    ]
    assert said[0] == "Continues as session 2 under the new setup and retests every core."


@pytest.mark.req("ALLCORE.continue")
def test_a_child_continued_from_a_bisect_of_steady_re_enters_steady_without_the_bisect():
    fake = paused_on_a_new_setup_in(Stage.BISECT, KERNEL_K1, KERNEL_K2, edges_hot={0: -2, 1: -2})
    assert fake.state.flow.bisect.entry is Stage.STEADY
    child = transition(fake.state, ContinueOnSetup(2), fake.world()).state
    assert (child.flow.stage, child.flow.bisect) == (Stage.STEADY, None)


@pytest.mark.req("ALLCORE.continue", "G12")
@pytest.mark.parametrize("validating", [False, True])
def test_a_child_continued_from_memory_or_a_validation_keeps_its_stage(validating):
    stage = Stage.TRANSIENT if validating else Stage.MEMORY
    fake = paused_on_a_new_setup_in(stage, KERNEL_K1, KERNEL_K2)
    parent = fake.state
    if validating:
        profile = tuple((r.core, r.value) for r in parent.cores)
        parent = replace(parent, flow=replace(parent.flow, stage=Stage.ENDURANCE, validating=profile))
    result = transition(parent, ContinueOnSetup(2), fake.world())
    assert (result.state.flow.stage, result.state.cores) == (parent.flow.stage, parent.cores)
    said = [effect.text for effect in result.effects if type(effect).__name__ == "Announce"]
    assert "re-enters" not in said[0]


PBO_FACT = "ppt 200.0 tdc 160.0 edc 225.0 scalar 1.0 boost 200.0"
SETUP = (
    ("app", "0.0.1"),
    ("bios", "A"),
    ("kernel", "K1"),
    ("memory_clocks", "fclk 2000 uclk 2000 mclk 3000 MHz"),
    ("microcode", "0xa"),
    ("pbo", PBO_FACT),
    ("ryzen_smu", "0.1.7 a1"),
    ("topology", "online 0-3"),
)


def moved(**facts: str) -> tuple[tuple[str, str], ...]:
    return tuple(sorted({**dict(SETUP), **facts}.items()))


def pbo(**parts: str) -> str:
    words = PBO_FACT.split()
    return " ".join(f"{name} {parts.get(name, value)}" for name, value in zip(words[::2], words[1::2], strict=True))


def paused_after(stage: Stage, setup: tuple[tuple[str, str], ...], **world) -> Fake:
    fake = paused_on_a_new_setup_in(stage, start_setup=SETUP, setup=setup, **world)
    assert fake.state.setup == SETUP
    return fake


def continued(parent: SessionState, fake: Fake) -> tuple[SessionState, str]:
    result = transition(parent, ContinueOnSetup(2), fake.world())
    said = next(effect.text for effect in result.effects if isinstance(effect, Announce) and effect.kind == "continued")
    return result.state, said


@pytest.mark.req("L24.d.reproof.full")
@pytest.mark.parametrize(
    "setup",
    [
        moved(bios="B"),
        moved(microcode="0xb"),
        moved(curve_shaper=SHAPER_SET),
        moved(smu_firmware="85.1"),
        moved(pbo=f"{PBO_FACT} fmax 5700.0"),
    ],
    ids=["BIOS", "microcode", "Curve Shaper", "a fact the rule does not name", "a PBO part the rule does not name"],
)
def test_a_continue_after_a_move_that_voids_all_proof_proves_every_core_again_from_its_value_as_a_start(setup):
    fake = paused_after(Stage.TRANSIENT, setup)
    parent = fake.state
    child, said = continued(parent, fake)
    assert [(r.phase, r.value, r.start, r.fb, r.count) for r in child.cores] == [
        (Phase.NOT_STARTED, 0, r.value, r.fb, 0) for r in parent.cores
    ]
    assert child.flow == Flow(Stage.SEARCH, Klass.T1, last_core=parent.flow.last_core)
    assert (
        said
        == "Continues as session 2 under the new setup and proves every core again in full, its value only a start."
    )


@pytest.mark.req("L24.d.reproof.full", "KC.1")
def test_a_continue_after_a_held_core_s_co_moved_proves_every_core_again_in_full():
    paused = transition(resuming_with_a_held_core(), evidence(False, {0: 0, 1: 0, 2: -9}), HELD).state
    child = transition(paused, ContinueOnSetup(2), replace(HELD, bios_co=((0, 0), (1, 0), (2, -9)))).state
    assert (child.flow.stage, child.flow.klass) == (Stage.SEARCH, Klass.T1)
    assert {r.phase for r in child.cores} == {Phase.NOT_STARTED}


@pytest.mark.req("L24.d.reproof.full")
def test_a_continue_after_a_held_core_s_co_moved_voids_the_proof_the_session_already_had():
    paused = transition(resuming_with_a_held_core(), evidence(False, {0: 0, 1: 0, 2: -9}), HELD).state
    proven = paused.with_core(CoreRecord(0, Phase.PROVEN, value=-3, count=1))
    child = transition(proven, ContinueOnSetup(2), replace(HELD, bios_co=((0, 0), (1, 0), (2, -9)))).state
    assert child.core(0) == CoreRecord(0, start=-3)


@pytest.mark.req("L24.d.reproof.full")
def test_a_continue_that_voids_all_proof_starts_a_proving_core_from_the_value_it_was_proving():
    fake = paused_after(Stage.SEARCH, moved(bios="B"))
    proving = CoreRecord(0, Phase.PROVE, value=-5, fb=-7, start=-2, count=1, crash_count=1)
    child, _ = continued(fake.state.with_core(proving), fake)
    assert child.core(0) == CoreRecord(0, start=-5, fb=-7, crash_count=1)


@pytest.mark.req("L24.d.reproof.full")
def test_a_continue_that_voids_all_proof_starts_a_walking_core_from_its_own_start_and_ends_a_validation():
    fake = paused_after(Stage.TRANSIENT, moved(bios="B"))
    walking = CoreRecord(0, Phase.COARSE, -5, fb=-7, best=-2, start=-2, walk_seconds=60.0, walk_tests=1, crash_count=1)
    profile = tuple((r.core, r.value) for r in fake.state.cores)
    parent = replace(fake.state.with_core(walking), flow=replace(fake.state.flow, validating=profile))
    child, _ = continued(parent, fake)
    assert child.core(0) == CoreRecord(0, start=-2, fb=-7, crash_count=1)
    assert child.flow.validating is None


@pytest.mark.req("L24.d.reproof.single")
@pytest.mark.parametrize(
    ("start_setup", "setup"),
    [
        (SETUP, moved(pbo=pbo(scalar="2.0"))),
        (SETUP, moved(pbo=pbo(boost="150.0"))),
        (tuple(item for item in SETUP if item[0] != "pbo"), SETUP),
    ],
    ids=["scalar", "boost", "a PBO fact that appeared"],
)
def test_a_continue_after_the_pbo_scalar_or_boost_moved_proves_every_value_again_from_the_single_core_class(
    start_setup, setup
):
    fake = paused_on_a_new_setup_in(Stage.TRANSIENT, start_setup=start_setup, setup=setup)
    parent = fake.state
    child, said = continued(parent, fake)
    assert [(r.phase, r.value, r.count, r.fb) for r in child.cores] == [
        (Phase.PROVE if r.value else Phase.PROVEN, r.value, 0, r.fb) for r in parent.cores
    ]
    assert child.flow == Flow(Stage.SEARCH, Klass.T1, last_core=parent.flow.last_core)
    assert said == "Continues as session 2 under the new setup and proves every core again from the single-core class."


@pytest.mark.req("L24.d.reproof.single")
def test_a_continue_in_the_first_class_after_the_scalar_moved_keeps_a_walk_going_and_proves_a_proven_core_again():
    fake = paused_after(Stage.SEARCH, moved(pbo=pbo(scalar="2.0")))
    walking = CoreRecord(0, Phase.COARSE, value=-5, best=-2, walk_tests=1)
    parent = fake.state.with_core(walking).with_core(CoreRecord(1, Phase.PROVEN, value=-3, count=1))
    child, _ = continued(parent, fake)
    assert child.cores == (walking, CoreRecord(1, Phase.PROVE, value=-3))


@pytest.mark.req("L24.d.reproof.single")
def test_a_continue_in_the_two_thread_class_after_the_scalar_moved_proves_a_proving_core_again_from_count_0():
    fake = paused_after(Stage.SEARCH, moved(pbo=pbo(scalar="2.0")))
    proving = CoreRecord(0, Phase.PROVE, value=-5, fb=-7, count=1)
    parent = replace(fake.state.with_core(proving), flow=replace(fake.state.flow, klass=Klass.T2))
    child, _ = continued(parent, fake)
    assert (child.core(0), child.flow.klass) == (CoreRecord(0, Phase.PROVE, value=-5, fb=-7), Klass.T1)


@pytest.mark.req("L24.d.reproof.two")
def test_a_continue_after_the_core_layout_moved_proves_the_two_thread_class_again_once_it_ran():
    fake = paused_after(Stage.SEARCH, moved(topology="online 0-2"))
    parent = fake.state
    assert parent.flow.klass is Klass.T1
    child, said = continued(parent, fake)
    assert (child.cores, child.flow) == (parent.cores, parent.flow)
    assert said == "Continues as session 2 under the new setup and proves the two-thread class again."
    proving = replace(parent, flow=replace(parent.flow, klass=Klass.T2))
    proving = proving.with_core(CoreRecord(0, Phase.PROVE, value=-5, count=1))
    child, _ = continued(proving, fake)
    assert (child.core(0).phase, child.core(0).value, child.flow.klass) == (Phase.PROVEN, -5, Klass.T1)


@pytest.mark.req("L24.d.reproof.two")
def test_a_continue_past_the_search_after_the_core_layout_moved_runs_the_two_thread_class_next():
    fake = paused_after(Stage.TRANSIENT, moved(topology="online 0-2"))
    held = {r.core: r.value for r in fake.state.cores}
    fake.post(ContinueOnSetup(2))
    while fake.worker is None:
        assert fake.progress()
    spec = fake.worker.spec
    assert (spec.stage, spec.klass, fake.state.core(spec.core).count) == (Stage.SEARCH, Klass.T2, 0)
    assert {r.core: r.value for r in fake.state.cores} == held


@pytest.mark.req("L24.d.reproof.allcore", "ALLCORE.continue")
@pytest.mark.parametrize(
    "setup",
    [
        moved(pbo=pbo(ppt="180.0")),
        moved(pbo=pbo(tdc="140.0")),
        moved(pbo=pbo(edc="200.0")),
        moved(memory_clocks="fclk 2100 uclk 2100 mclk 3100 MHz"),
    ],
    ids=["PPT", "TDC", "EDC", "memory clocks"],
)
def test_a_continue_after_a_power_limit_or_the_memory_clocks_moved_runs_the_all_core_stages_again(setup):
    fake = paused_after(Stage.MEMORY, setup)
    parent = fake.state
    floors = dict(parent.flow.allcore.floors)
    child, said = continued(parent, fake)
    assert child.flow.stage is Stage.STEADY
    assert {r.core: r.value for r in child.cores} == {core: min(0, floor + 3) for core, floor in floors.items()}
    assert said == "Continues as session 2 under the new setup and runs the all-core stages again."
    for standing in (Stage.FINALIZE, Stage.LIVE1):
        back = Live1(index=1, back=Stage.FINALIZE) if standing is Stage.LIVE1 else None
        late = replace(parent, flow=replace(parent.flow, stage=standing, live1=back))
        child, _ = continued(late, fake)
        assert (child.flow.stage, child.flow.live1) == (Stage.STEADY, None)
    early = paused_after(Stage.LIVE1, setup)
    child, _ = continued(early.state, early)
    assert (child.cores, child.flow) == (early.state.cores, early.state.flow)


@pytest.mark.req("L24.d.reproof.allcore")
@pytest.mark.parametrize("stage", [Stage.LIVE1, Stage.MEMORY])
def test_a_continue_of_a_validation_after_a_power_limit_moved_proves_it_as_a_tuning_pass(stage):
    fake = paused_after(stage, moved(pbo=pbo(ppt="180.0")))
    profile = tuple((r.core, r.value) for r in fake.state.cores)
    owed = (Stage.LIVE1,) if stage is Stage.LIVE1 else ()
    parent = replace(fake.state, flow=replace(fake.state.flow, validating=profile, unreplayed=owed))
    child, _ = continued(parent, fake)
    assert (child.flow.validating, child.flow.unreplayed) == (None, ())
    assert child.flow.stage is (Stage.LIVE1 if stage is Stage.LIVE1 else Stage.STEADY)


@pytest.mark.req("L24.d.reproof.none")
@pytest.mark.parametrize(
    "setup",
    [moved(app="0.0.2"), moved(ryzen_smu="0.1.8 b2"), moved(pbo=PBO_FACT.replace(" ", "  "))],
    ids=["the tuner version", "ryzen_smu", "a PBO fact that reads the same parts"],
)
@pytest.mark.parametrize("stage", [Stage.SEARCH, Stage.TRANSIENT, Stage.MEMORY])
def test_a_continue_after_the_tuner_version_or_ryzen_smu_moved_goes_on_where_the_parent_stood(setup, stage):
    fake = paused_after(stage, setup)
    parent = fake.state
    child, said = continued(parent, fake)
    assert (child.cores, child.flow) == (parent.cores, parent.flow)
    assert said == "Continues as session 2 under the new setup and proves nothing again."


@pytest.mark.req("L24.d.reproof.widest")
def test_a_continue_after_several_moves_takes_the_widest_re_proof_and_the_kernel_s_last_pass():
    fake = paused_after(Stage.MEMORY, moved(pbo=pbo(ppt="180.0", scalar="2.0")))
    child, said = continued(fake.state, fake)
    assert (child.flow.stage, child.flow.klass, child.flow.carried) == (Stage.SEARCH, Klass.T1, False)
    assert said.endswith("proves every core again from the single-core class.")
    fake = paused_after(Stage.MEMORY, moved(pbo=pbo(ppt="180.0"), kernel="K2"))
    child, said = continued(fake.state, fake)
    assert (child.flow.stage, child.flow.carried) == (Stage.STEADY, True)
    assert (
        said == "Continues as session 2 under the new setup and runs the all-core stages again and retests every core."
    )


@pytest.mark.req("L24.reproof.explorer", "L05.explorer")
@pytest.mark.parametrize(
    ("stage", "setup"),
    [
        (Stage.TRANSIENT, moved(bios="B")),
        (Stage.TRANSIENT, moved(pbo=pbo(scalar="2.0"))),
        (Stage.TRANSIENT, moved(topology="online 0-2")),
        (Stage.MEMORY, moved(pbo=pbo(ppt="180.0"))),
        (Stage.MEMORY, moved(memory_clocks="fclk 2100 uclk 2100 mclk 3100 MHz")),
    ],
    ids=["BIOS", "scalar", "core layout", "PPT", "memory clocks"],
)
def test_a_continued_session_completes_only_on_proof_its_new_setup_still_holds(stage, setup):
    fake = paused_after(stage, setup)
    fake.post(ContinueOnSetup(2))
    run_to_rest(fake, 20_000)
    assert (fake.state.session_id, fake.state.lifecycle) == (2, Lifecycle.COMPLETED)


@pytest.mark.req("L01.2.stored")
@pytest.mark.parametrize(("held", "refused"), [((1, "paused"), None), ((9, "paused"), "Session 9 is paused")])
def test_a_restart_supersedes_its_own_held_parent_but_not_another_held_session(held, refused):
    fake = paused_on_a_new_setup()
    result = transition(fake.state, RestartOnSetup(2, acknowledged=True), replace(fake.world(), held_session=held))
    assert result.refused == refused or (refused is not None and result.refused.startswith(refused))


@pytest.mark.req("L24.d.restart", "L24.l24b.restart")
def test_restart_begins_a_fresh_session_from_the_parent_s_config_and_supersedes_the_parent():
    fake = paused_on_a_new_setup()
    parent = fake.state
    result = transition(parent, RestartOnSetup(2, acknowledged=True), fake.world())
    child = result.state
    assert (child.session_id, child.lifecycle, child.config, child.setup) == (
        2,
        Lifecycle.RUNNING,
        parent.config,
        (("bios", "B"),),
    )
    assert all(r.phase is Phase.NOT_STARTED for r in child.cores)
    assert child.flow.stage is Stage.SEARCH
    [supersede] = [effect for effect in result.effects if isinstance(effect, Supersede)]
    assert (supersede.parent.status, supersede.origin, supersede.child.session_id) == ("superseded", "restart", 2)
    assert result.effects[0] is supersede


@pytest.mark.req("L24.d.refuse", "L24.l24b.events", "T22.F13")
@pytest.mark.parametrize("choice", [ContinueOnSetup(2), RestartOnSetup(2, acknowledged=True)])
def test_a_choice_is_refused_unless_the_session_paused_on_a_setup_that_still_differs(choice):
    fake = paused_on_a_new_setup()
    fake.setup = (("bios", "A"),)
    unchanged = transition(fake.state, choice, fake.world())
    assert unchanged.refused == "Nothing changed: Resume."
    fake.setup = (("bios", "A"), ("python", "3.14.7"), ("zenpower", "0.4.0"))
    recorded_only = transition(fake.state, choice, fake.world())
    assert recorded_only.refused == "Nothing changed: Resume."
    running = running_fake()
    assert "only a session paused as setup_changed" in transition(running.state, choice, running.world()).refused


@pytest.mark.req("T22.F13")
@pytest.mark.parametrize("choice", [ContinueOnSetup(2), RestartOnSetup(2, acknowledged=True)])
def test_a_choice_after_only_the_power_state_moved_names_that_move_and_asks_for_it_back(choice):
    fake = running_fake()
    recorded = dict(fake.power)["platform profile"]
    fake.power = (("platform profile", "power-saver"),)
    fake.fire()
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    result = transition(fake.state, choice, fake.world())
    assert recorded != "power-saver"
    assert result.refused == "Only the power changed: put it back and Resume."
    assert result.state == fake.state


@pytest.mark.req("T22.F6")
@pytest.mark.parametrize("choice", [ContinueOnSetup(2), RestartOnSetup(2, acknowledged=True)])
def test_a_choice_while_a_core_s_co_cannot_be_read_is_refused_naming_it(choice):
    fake = paused_on_a_new_setup()
    reads = dict(fake.world().bios_co)
    world = replace(fake.world(), bios_co=tuple((core, None if core == 1 else value) for core, value in reads.items()))
    result = transition(fake.state, choice, world)
    assert result.refused == "the CO of core 1 could not be read"
    assert result.state == fake.state
    assert result.effects == ()


def test_a_restart_the_start_gates_refuse_leaves_the_parent_paused_and_untouched():
    fake = paused_on_a_new_setup()
    world = replace(fake.world(), preflight_refusal="the SMU is held by ryzenadj")
    result = transition(fake.state, RestartOnSetup(2, acknowledged=True), world)
    assert "held by ryzenadj" in result.refused
    assert result.state == fake.state
    assert result.effects == ()


@pytest.mark.req("Q4.hint")
@pytest.mark.parametrize(
    ("choice", "kinds"),
    [
        (Resume(1), []),
        (ContinueOnSetup(2), ["continued"]),
        (RestartOnSetup(2, acknowledged=True), ["started", "starts", "acknowledged", "restarted"]),
    ],
    ids=["resume", "continue", "restart"],
)
def test_resume_continue_and_restart_never_take_a_hint(choice, kinds):
    fake = paused_on_a_new_setup()
    world = replace(fake.world(), completed=(completed(7, ((0, -12), (1, -6)), fake.setup, fake.power),))
    result = transition(fake.state, choice, world)
    said = [effect for effect in result.effects if type(effect).__name__ == "Announce"]
    assert {r.core: r.start for r in result.state.cores} == {0: 0, 1: 0}
    assert [effect.kind for effect in said] == kinds
    assert [effect.text for effect in said if "session 7" in effect.text] == []


HELD = World(
    cpus_of=((0, (0, 1)), (1, (2, 3)), (2, (4, 5))),
    domain_of=((0, 0), (1, 0), (2, 0)),
    bios_co=((0, 0), (1, 0), (2, -5)),
    co_range=(-50, 10),
)


def resuming_with_a_held_core():
    started = transition(SessionState(), Start(CFG, 1, 0, True), HELD).state
    paused = replace(
        started, lifecycle=Lifecycle.PAUSED, slot=None, pause=Pause(PauseReason.USER, "paused by the user")
    )
    return paused


def evidence(
    same_boot: bool, reads: dict, written: dict | None = None, marked: bool = False, written_now: tuple[int, ...] = ()
) -> CrashEvidenceRead:
    stood = written or ({0: 0, 1: 0} if marked else {})
    return CrashEvidenceRead(
        Resume(1),
        dirty_end=not same_boot,
        same_boot=same_boot,
        was_running=False,
        co_now=tuple(sorted(reads.items())),
        expected=tuple(sorted(expected_on(resuming_with_a_held_core(), {}, stood, same_boot).items())),
        marked_now=marked,
        booted=tuple(
            (core, value)
            for core, value in sorted(reads.items())
            if not (same_boot or marked or value is None or core in written_now)
        ),
    )


def first_test_of_a_session_with_a_held_core(base=((0, 0), (1, 0), (2, -5)), **world):
    started = transition(SessionState(), Start(CFG, 1, 0, True), replace(HELD, bios_co=base)).state
    reads = {0: 0, 1: 0, 2: -5}
    seen = replace(HELD, co_now=tuple(sorted(reads.items())), resident=((0, 0), (1, 0)))
    return transition(started, ContinuationDue(started.slot.token), replace(seen, **world))


def test_a_test_with_every_co_as_left_starts():
    result = first_test_of_a_session_with_a_held_core()
    assert isinstance(result.state.slot, InFlight)


@pytest.mark.parametrize(
    ("reads", "reason", "cores", "says"),
    [
        ({0: 0, 1: 0, 2: -9}, PauseReason.OUTSIDE_WRITE, (2,), "core 2 -5 to -9"),
        ({0: -4, 1: 0, 2: -5}, PauseReason.OUTSIDE_WRITE, (0,), "core 0 0 to -4"),
        ({0: 0, 1: None, 2: -5}, PauseReason.SMU_READ, (1,), "the CO of core 1 could not be read"),
        (None, PauseReason.SMU_READ, (0, 1, 2), "the CO of core 0, 1, 2 could not be read"),
    ],
)
@pytest.mark.req(
    "D3", "INV.L31", "L08.d.l31", "L31.4", "ENTRY_READS.2", "TM.I_M1", "VERDICT.31", "VERDICT.32", "WRITER.held"
)
def test_a_moved_or_unread_co_pauses_before_the_test_starts(reads, reason, cores, says):
    co_now = None if reads is None else tuple(sorted(reads.items()))
    result = first_test_of_a_session_with_a_held_core(co_now=co_now)
    assert (result.state.pause.reason, result.state.pause.cores) == (reason, cores)
    assert says in result.state.pause.detail
    assert not any(type(effect).__name__ == "StartWorker" for effect in result.effects)


def test_an_owned_core_the_rig_forgot_is_not_compared():
    result = first_test_of_a_session_with_a_held_core(co_now=((0, -4), (1, 0), (2, -5)), resident=())
    assert isinstance(result.state.slot, InFlight)


@pytest.mark.req("VERDICT.sleep")
def test_after_a_sleep_gap_an_owned_core_may_read_its_boot_value_or_0_and_a_held_core_only_its_base():
    wrote = ((0, -4), (1, -4))
    for left in (0, -3):
        woken = first_test_of_a_session_with_a_held_core(
            co_now=((0, left), (1, -4), (2, -5)), resident=wrote, gap_grew=True, base=((0, -3), (1, 0), (2, -5))
        )
        assert isinstance(woken.state.slot, InFlight)
        asleep = first_test_of_a_session_with_a_held_core(
            co_now=((0, left), (1, -4), (2, -5)), resident=wrote, base=((0, -3), (1, 0), (2, -5))
        )
        assert (asleep.state.pause.reason, asleep.state.pause.cores) == (PauseReason.OUTSIDE_WRITE, (0,))
    foreign = first_test_of_a_session_with_a_held_core(
        co_now=((0, -9), (1, -4), (2, -5)), resident=wrote, gap_grew=True, base=((0, -3), (1, 0), (2, -5))
    )
    assert (foreign.state.pause.reason, foreign.state.pause.cores) == (PauseReason.OUTSIDE_WRITE, (0,))
    for reads in (-9, 0):
        held_moved = first_test_of_a_session_with_a_held_core(co_now=((0, 0), (1, 0), (2, reads)), gap_grew=True)
        assert (held_moved.state.pause.reason, held_moved.state.pause.cores) == (PauseReason.OUTSIDE_WRITE, (2,))


@pytest.mark.req("L31.b", "ENTRY_READS.1")
def test_an_outside_write_between_two_tests_of_one_stage_pauses_the_second():
    fake = fresh(2, [-3, -2], 1, max_offset=-5, k_1t=2)
    start(fake)
    fake.fire()
    stage = fake.state.flow.stage
    fake.deliver()
    fake.co[0] = -9
    fake.outside.add(0)
    while fake.worker is None and fake.state.lifecycle is Lifecycle.RUNNING:
        fake.fire()
    assert fake.state.lifecycle is Lifecycle.PAUSED
    assert (fake.state.pause.reason, fake.state.pause.cores, fake.state.flow.stage) == (
        PauseReason.OUTSIDE_WRITE,
        (0,),
        stage,
    )


def completed_with_a_held_core():
    started = transition(SessionState(), Start(CFG, 1, 0, True), HELD).state
    return replace(stored(started), status="completed")


@pytest.mark.parametrize(
    ("world", "says"),
    [
        (replace(HELD, bios_co=((0, 0), (1, None), (2, -5))), "the CO of core 1 could not be read"),
        (replace(HELD, bios_co=((0, 0), (1, 0))), "the CO of core 2 could not be read"),
        (
            replace(HELD, power=(("platform profile", "power-saver"),)),
            "Power profile absent to power-saver. Put the power back, then Validate.",
        ),
        (replace(HELD, held_session=(4, "paused")), "Session 4 is paused: Resume or Abort it first."),
    ],
)
@pytest.mark.req("KC.7", "L01.2.stored")
def test_validate_refuses_a_moved_held_core_an_unread_co_or_a_moved_power_state(world, says):
    done = completed_with_a_held_core()
    assert says in refusal(SessionState(), ValidateProfile(1), replace(world, stored=done))


@pytest.mark.req("D86", "T22.F6")
def test_validate_on_a_moved_held_core_pauses_as_setup_changed_naming_it():
    done = completed_with_a_held_core()
    moved = replace(HELD, bios_co=((0, 0), (1, 0), (2, -9)), stored=done)
    result = transition(SessionState(), ValidateProfile(1), moved)
    assert (result.state.pause.reason, result.state.pause.cores) == (PauseReason.SETUP_CHANGED, (2,))
    assert result.state.pause.detail == "CO on core 2 -5 to -9. Put it back and Resume, or Continue or Restart."


@pytest.mark.req("D86", "T22.F6")
def test_a_held_core_unread_at_start_that_reads_now_is_named_as_unread_at_start():
    started = transition(SessionState(), Start(CFG, 1, 0, True), replace(HELD, bios_co=((0, 0), (1, 0), (2, None))))
    done = replace(stored(started.state), status="completed")
    result = transition(SessionState(), ValidateProfile(1), replace(HELD, stored=done))
    assert (result.state.pause.reason, result.state.pause.cores) == (PauseReason.SETUP_CHANGED, (2,))
    assert result.state.pause.detail.startswith("CO on core 2 unread to -5. ")


def test_validate_starts_when_the_held_cores_and_the_power_state_are_as_recorded():
    done = completed_with_a_held_core()
    as_recorded = replace(HELD, bios_co=((0, 0), (1, 0), (2, -5)), stored=done)
    assert transition(SessionState(), ValidateProfile(1), as_recorded).state.lifecycle is Lifecycle.RUNNING


def completed_at(value: int, boot_set: int, baseline: int = 0):
    done = completed_with_a_held_core()
    cores = tuple(replace(r, value=value) for r in done.cores)
    rests_at = tuple((core, baseline) for core, _ in done.baseline)
    config = replace(done.config, safety_margin=1)
    return replace(done, config=config, cores=cores, baseline=rests_at, base_co=((0, boot_set), (1, boot_set), (2, -5)))


@pytest.mark.req("KC.7")
def test_validate_asks_before_it_writes_over_a_co_its_session_did_not_leave_and_starts_once_acknowledged():
    world = replace(HELD, bios_co=((0, -7), (1, -4), (2, -5)), stored=completed_at(-4, -2, baseline=-1))
    question = "CO this session did not leave on core 0 (-7), core 1 (-4); Validate replaces it with its own values."
    assert refusal(SessionState(), ValidateProfile(1), world) == ASK_ON
    assert transition(SessionState(), ValidateProfile(1), world).asks == (question,)
    told = transition(SessionState(), ValidateProfile(1, acknowledged=True), world)
    assert (told.refused, told.state.lifecycle) == (None, Lifecycle.RUNNING)
    assert f"acknowledged: {question}" in [f"{e.kind}: {e.text}" for e in told.effects if isinstance(e, Announce)]


@pytest.mark.req("KC.7")
def test_validate_asks_before_a_pause_for_a_changed_setup_sends_a_co_its_session_did_not_leave_back():
    world = replace(HELD, bios_co=((0, -7), (1, 0), (2, -9)), stored=completed_at(-4, -2, baseline=-1))
    question = "CO this session did not leave on core 0 (-7); Validate replaces it with its own values."
    asked = transition(SessionState(), ValidateProfile(1), world)
    assert (asked.refused, asked.asks, asked.effects, asked.state) == (ASK_ON, (question,), (), SessionState())
    told = transition(SessionState(), ValidateProfile(1, acknowledged=True), world)
    assert (told.refused, told.state.pause.reason) == (None, PauseReason.SETUP_CHANGED)
    assert f"acknowledged: {question}" in [f"{e.kind}: {e.text}" for e in told.effects if isinstance(e, Announce)]


@pytest.mark.req("KC.7")
@pytest.mark.parametrize(
    "reads", [-3, 0, -2, -1], ids=["its final value", "0", "the value the boot set", "its baseline"]
)
def test_validate_asks_nothing_over_a_value_its_session_left_on_a_core(reads):
    world = replace(HELD, bios_co=((0, reads), (1, 0), (2, -5)), stored=completed_at(-4, -2, baseline=-1))
    result = transition(SessionState(), ValidateProfile(1), world)
    assert (result.refused, result.asks, result.state.lifecycle) == (None, (), Lifecycle.RUNNING)
    assert not [e for e in result.effects if isinstance(e, Announce) and e.kind == "acknowledged"]


@pytest.mark.req("D48", "D7", "G10.read", "KC.4", "L18.d.8.read", "TERMS.pause_reasons", "VERDICT.40")
def test_a_core_whose_co_cannot_be_read_pauses_as_smu_read_naming_it():
    result = transition(resuming_with_a_held_core(), evidence(True, {0: 0, 1: None, 2: -5}), HELD)
    assert result.state.pause.reason is PauseReason.SMU_READ
    assert result.state.pause.cores == (1,)
    missing = transition(resuming_with_a_held_core(), evidence(True, {0: 0, 1: 0}), HELD)
    assert missing.state.pause.reason is PauseReason.SMU_READ
    assert missing.state.pause.cores == (2,)
    for core, reads in enumerate(({0: None, 1: 0, 2: -5}, {0: 0, 1: None, 2: -5}, {0: 0, 1: 0, 2: None})):
        rebooted = transition(resuming_with_a_held_core(), evidence(False, reads), HELD)
        assert (rebooted.state.pause.reason, rebooted.state.pause.cores) == (PauseReason.SMU_READ, (core,))


@pytest.mark.req("L18.d.8.reboot", "T22.F6", "TM.I_M5", "VERDICT.36")
def test_after_a_reboot_only_a_held_core_s_bios_change_pauses_as_setup_changed():
    owned_moved = transition(resuming_with_a_held_core(), evidence(False, {0: -7, 1: 0, 2: -5}), HELD)
    assert owned_moved.state.lifecycle is Lifecycle.RUNNING
    assert NAMED_ONCE in owned_moved.effects
    held_moved = transition(resuming_with_a_held_core(), evidence(False, {0: 0, 1: 0, 2: -9}), HELD)
    assert held_moved.state.pause.reason is PauseReason.SETUP_CHANGED
    assert held_moved.state.pause.detail == "CO on core 2 -5 to -9. Put it back and Resume, or Continue or Restart."
    assert held_moved.state.pause.cores == (2,)


@pytest.mark.req("KC.1")
def test_a_held_core_s_bios_change_can_be_continued_and_the_child_takes_the_co_read_now_as_its_base():
    paused = transition(resuming_with_a_held_core(), evidence(False, {0: 0, 1: 0, 2: -9}), HELD).state
    now = replace(HELD, bios_co=((0, 0), (1, 0), (2, -9)))
    child = transition(paused, ContinueOnSetup(2), now).state
    assert (child.session_id, child.lifecycle, child.base_co) == (2, Lifecycle.RUNNING, now.bios_co)
    assert transition(paused, ContinueOnSetup(2), HELD).refused == "Nothing changed: Resume."


@pytest.mark.req("G10.outside", "KC.2", "L18.d.8.sameboot")
def test_in_the_same_boot_a_core_off_its_last_write_or_its_base_pauses_as_an_outside_write():
    owned = transition(resuming_with_a_held_core(), evidence(True, {0: -4, 1: 0, 2: -5}, {0: -3, 1: 0}), HELD)
    assert owned.state.pause.reason is PauseReason.OUTSIDE_WRITE
    assert owned.state.pause.detail == "core 0 -3 to -4"
    held = transition(resuming_with_a_held_core(), evidence(True, {0: -3, 1: 0, 2: -6}, {0: -3, 1: 0}), HELD)
    assert held.state.pause.reason is PauseReason.OUTSIDE_WRITE
    assert held.state.pause.cores == (2,)
    left = transition(resuming_with_a_held_core(), evidence(True, {0: -3, 1: 0, 2: -5}, {0: -3, 1: 0}), HELD)
    assert left.state.lifecycle is Lifecycle.RUNNING
    assert (NAMED_ONCE in left.effects, left.state.base_co) == (False, ((0, 0), (1, 0), (2, -5)))


@pytest.mark.req("VERDICT.sleep", "KC.2", "L18.d.8.sameboot")
@pytest.mark.parametrize("marked", [False, True], ids=["as journaled", "as the stock marker names"])
def test_a_resume_after_a_sleep_goes_on_only_where_the_sleep_can_have_put_the_value(marked):
    booted = replace(HELD, bios_co=((0, -7), (1, 0), (2, -5)))
    started = transition(SessionState(), Start(CFG, 1, 0, True), booted).state
    paused = replace(
        started, lifecycle=Lifecycle.PAUSED, slot=None, pause=Pause(PauseReason.USER, "paused by the user")
    )

    def resumed(reads: dict, slept: bool = True) -> SessionState:
        found = evidence(True, {0: -3, 1: 0, 2: -5, **reads}, {0: -3, 1: 0}, marked=marked)
        return transition(paused, found, replace(booted, gap_grew=slept)).state

    assert [resumed({0: value}).lifecycle for value in (-3, -7, 0)] == [Lifecycle.RUNNING] * 3
    for reads, slept, cores in (({0: -4}, True, (0,)), ({2: 0}, True, (2,)), ({0: -7}, False, (0,))):
        left = resumed(reads, slept)
        assert (left.pause.reason, left.pause.cores) == (PauseReason.OUTSIDE_WRITE, cores), reads


@pytest.mark.req("KC.3")
def test_stock_on_an_owned_core_is_the_tool_s_own_revert_only_in_the_boot_the_marker_names():
    reads, written = {0: 0, 1: 0, 2: -5}, {0: -3, 1: 0}
    marked = transition(resuming_with_a_held_core(), evidence(True, reads, written, marked=True), HELD)
    assert marked.state.lifecycle is Lifecycle.RUNNING
    unmarked = transition(resuming_with_a_held_core(), evidence(True, reads, written), HELD)
    assert unmarked.state.pause.reason is PauseReason.OUTSIDE_WRITE


def test_a_test_value_at_or_past_its_fail_bound_pauses_as_internal_instead_of_running():
    fake = running_fake()
    bad = replace(fake.state.core(0), phase=Phase.PROVE, value=-8, fb=-8)
    fake.state = fake.state.with_core(bad)
    fake.fire()
    assert fake.state.pause.reason is PauseReason.INTERNAL
    assert fake.worker is None


@pytest.mark.req("L31.1", "VERDICT.39")
def test_a_sleep_between_tests_rewrites_every_owned_core():
    fake = running_fake()
    fake.gap_grew = True
    fake.bios = {0: -3, 1: -3}
    fake.state = replace(fake.state, base_co=((0, -3), (1, -3)))
    fake.co = {0: -3, 1: -3}
    fake.fire()
    assert fake.co[1] == 0
    assert fake.co[0] == fake.worker.spec.value


@pytest.mark.req("INV.L21", "K15", "L21.a")
def test_consecutive_first_value_fails_pause_at_the_threshold():
    fake = fresh(2, [0, 0], 1, max_offset=-20, k_1t=2, start_failure_threshold=2)
    start(fake)
    while fake.state.lifecycle is Lifecycle.RUNNING:
        fake.progress()
    assert fake.state.pause.reason is PauseReason.START_FAILURES


@pytest.mark.req("C5", "G5", "K17.retries", "L20.G5", "L20.G5.name")
@pytest.mark.parametrize(
    ("detail", "said"),
    [
        (
            "CPU temperature 96.3 C at the 95 C safety limit during the test",
            "4 thermal stops in a row at the 95 C limit; the last: CPU temperature 96.3 C at the 95 C safety limit"
            " during the test",
        ),
        ("", "4 thermal stops in a row at the 95 C limit"),
    ],
)
def test_the_fourth_thermal_stop_in_a_row_gives_up_naming_the_temperature(detail, said):
    fake = running_fake()
    fake.fire()
    for _ in range(4):
        fake.deliver(Report(Group.THERMAL, 5.0, detail=detail))
        if fake.state.lifecycle is not Lifecycle.RUNNING:
            break
        fake.fire()
    assert (fake.state.pause.reason, fake.state.pause.detail) == (PauseReason.THERMAL, said)


@pytest.mark.req("U51")
def test_a_failed_hint_at_minus_one_settles_at_stock():
    cfg = MachineConfig(Mode.CO, Method.SEQUENTIAL, (0,))
    rec = search.resolve_start(CoreRecord(0, start=-1), cfg)
    rec = search.on_fail(rec, cfg, Klass.T1, 60.0).record
    assert (rec.phase, rec.value, rec.best) == (Phase.PROVEN, 0, None)


@pytest.mark.req("K14", "L04.budget")
def test_the_walk_budget_ends_the_walk_at_the_best_pass():
    cfg = MachineConfig(Mode.CO, Method.SEQUENTIAL, (0,), walk_budget_s=100.0)
    rec = search.resolve_start(CoreRecord(0), cfg)
    rec = search.on_pass(rec, cfg, Klass.T1, 60.0).record
    rec = search.on_pass(rec, cfg, Klass.T1, 60.0).record
    assert (rec.phase, rec.value) == (Phase.PROVE, -10)


def test_a_core_with_no_test_cannot_pass_or_fail():
    for verdict in (search.on_pass, search.on_fail):
        with pytest.raises(ValueError):
            verdict(CoreRecord(0), CFG, Klass.T1, 1.0)


SPEC = Spec(Klass.T1, 0, -5, (0,), 1.0)
GOOD = SessionState(
    lifecycle=Lifecycle.RUNNING,
    session_id=1,
    config=CFG,
    baseline=((0, 0), (1, 0)),
    cores=(CoreRecord(0), CoreRecord(1)),
    flow=Flow(Stage.SEARCH),
    slot=Waiting(1, 0.0),
)


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"lifecycle": Lifecycle.IDLE}, "IDLE"),
        ({"slot": None}, "RUNNING"),
        ({"lifecycle": Lifecycle.PAUSING}, "PAUSING"),
        ({"lifecycle": Lifecycle.PAUSED}, "PAUSED"),
        ({"lifecycle": Lifecycle.COMPLETED}, "terminal"),
        ({"config": None}, "no config"),
        ({"cores": (CoreRecord(1), CoreRecord(0))}, "selected cores"),
    ],
)
def test_an_illegal_session_state_cannot_be_built(changes, says):
    with pytest.raises(ValueError, match=says):
        replace(GOOD, **changes)


def test_the_legal_pausing_and_paused_shapes_can_be_built():
    pause = Pause(PauseReason.USER, "user")
    assert replace(GOOD, lifecycle=Lifecycle.PAUSING, slot=InFlight(2, SPEC), pause=pause).lifecycle
    assert replace(GOOD, lifecycle=Lifecycle.PAUSED, slot=None, pause=pause).pause == pause


def test_a_session_on_its_way_to_a_pause_is_stored_as_running_and_any_other_under_its_own_name():
    pause = Pause(PauseReason.USER, "user")
    pausing = replace(GOOD, lifecycle=Lifecycle.PAUSING, slot=InFlight(2, SPEC), pause=pause)
    paused = replace(GOOD, lifecycle=Lifecycle.PAUSED, slot=None, pause=pause)
    assert [stored(s).status for s in (GOOD, pausing, paused)] == ["running", "running", "paused"]


def test_a_core_the_session_does_not_own_has_no_record():
    with pytest.raises(KeyError):
        GOOD.core(7)


def test_a_full_run_after_every_edge_still_completes():
    fake = running_fake()
    run_to_rest(fake, 2000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED


@pytest.mark.req("D53", "K17.limit", "L20.d.wait")
@pytest.mark.parametrize(("tjmax", "limit"), [(None, 95.0), (89.0, 89.0), (100.0, 95.0)])
def test_each_test_runs_under_the_lower_of_the_set_limit_and_the_model_tjmax_and_cools_below_it(tjmax, limit):
    fake = running_fake()
    fake.tjmax_c = tjmax
    while fake.worker is None:
        assert fake.progress()
    assert fake.worker.spec.thermal_limit_c == limit
    fake.deliver(Report(Group.THERMAL, 5.0))
    assert fake.state.slot.cool_below_c == limit - fake.state.config.cool_margin_c


@pytest.mark.req("T22.F6")
def test_a_start_where_every_core_reads_0_needs_no_acknowledgement():
    started = transition(SessionState(), Start(CFG, 1, 0, False), LAYOUT)
    assert started.refused is None
    assert started.state.session_id == 1


@pytest.mark.req("EC.G5")
@pytest.mark.parametrize(("evidence", "failed"), [(True, True), (False, False)])
def test_a_search_pass_with_a_record_from_the_tested_core_fails_that_value(evidence, failed):
    fake = fresh(2, [-12, -6], 1, max_offset=-20, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not Stage.SEARCH:
        assert fake.progress()
    core = fake.worker.spec.core
    value = dict(fake.worker.spec.vector)[core]
    fake.deliver(Report(Group.PASS, 1.0, evidence=(Evidence(core, True),) if evidence else ()))
    assert (fake.state.core(core).fb == value) is failed


@pytest.mark.req("EC.G5", "SUSPECT.mce")
@pytest.mark.parametrize(
    ("group", "failed"),
    [(Group.SUSPECT, True), (Group.THERMAL, False), (Group.APPARATUS, False)],
)
def test_a_record_from_the_tested_core_fails_a_search_suspect_as_it_fails_a_pass_and_no_other_verdict(group, failed):
    fake = fresh(2, [-12, -6], 1, max_offset=-20, k_1t=2, wait_between_cores_s=0.0)
    start(fake)
    while fake.worker is None or fake.worker.spec.stage is not Stage.SEARCH:
        assert fake.progress()
    core = fake.worker.spec.core
    value = dict(fake.worker.spec.vector)[core]
    suspect = "hung" if group is Group.SUSPECT else ""
    fake.deliver(Report(group, 1.0, evidence=(Evidence(core, True),), suspect=suspect))
    assert (fake.state.core(core).fb == value) is failed


@pytest.mark.req("TERMS.kvw_order")
@pytest.mark.parametrize(
    ("vector", "order"),
    [
        (((1, -10), (0, -5)), [0, 1]),
        (((0, -12), (1, -3)), [1, 0]),
    ],
)
def test_a_vector_change_writes_its_loosening_cores_before_its_tightening_ones(vector, order):
    from corecycler.tuner.machine.session import _start_test
    from corecycler.tuner.machine.types import WriteCO

    fake = running_fake()
    waiting = fake.state
    fake.fire()
    spec = replace(fake.state.slot.spec, vector=vector)
    spec = replace(spec, value=dict(vector)[spec.core])
    held = replace(fake.world(), resident=((0, -10), (1, -5)), co_now=((0, -10), (1, -5)), gap_grew=False)
    result = _start_test(waiting, waiting.flow, spec, held)
    assert [effect.core for effect in result.effects if isinstance(effect, WriteCO)] == order


@pytest.mark.req("TERMS.kvw_order")
def test_a_core_whose_held_value_is_unknown_is_written_between_the_loosening_and_the_tightening_ones():
    from corecycler.tuner.machine.session import _start_test
    from corecycler.tuner.machine.types import WriteCO

    fake = running_fake()
    waiting = fake.state
    fake.fire()
    vector = ((1, -10), (0, -5))
    spec = replace(fake.state.slot.spec, vector=vector, value=dict(vector)[fake.state.slot.spec.core])
    held = replace(fake.world(), resident=((1, -5),), co_now=((0, -10), (1, -5)), gap_grew=False)
    result = _start_test(waiting, waiting.flow, spec, held)
    assert [effect.core for effect in result.effects if isinstance(effect, WriteCO)] == [0, 1]


@pytest.mark.req("TERMS.kvw_order")
def test_a_loosening_core_is_written_before_a_core_whose_held_value_is_unknown():
    from corecycler.tuner.machine.session import _start_test
    from corecycler.tuner.machine.types import WriteCO

    fake = running_fake()
    waiting = fake.state
    fake.fire()
    vector = ((1, -10), (0, -5))
    spec = replace(fake.state.slot.spec, vector=vector, value=dict(vector)[fake.state.slot.spec.core])
    held = replace(fake.world(), resident=((0, -10),), co_now=((0, -10), (1, -5)), gap_grew=False)
    result = _start_test(waiting, waiting.flow, spec, held)
    assert [effect.core for effect in result.effects if isinstance(effect, WriteCO)] == [0, 1]


BALANCED = (("platform profile", "balanced"),)
SHAPER_SET = "Min 0/0/0, Low -13/-11/-6, Medium -13/-9/-6, High -7/-5/-2, Max 0/0/0"


def newest(base_co=((0, 0), (1, 0)), setup=(("bios", "A"),), power=BALANCED) -> Stored:
    return replace(stored(running_fake().state), session_id=3, base_co=base_co, setup=setup, power=power)


ASKED = replace(LAYOUT, setup=(("bios", "A"),), power=BALANCED)


def asked(world: World, cfg: MachineConfig = CFG) -> tuple[str, ...]:
    result = transition(SessionState(), Start(cfg, 4, 0, False), world)
    assert (result.state, result.effects, result.refused) == (
        SessionState(),
        (),
        "Run again with --acknowledge to start.",
    )
    return result.asks


@pytest.mark.req("C14", "L01.15.changed", "L01.15.list", "L01.15.shaper", "L01.15.held", "L01.15.setup", "D54")
@pytest.mark.parametrize(
    ("world", "cfg", "line"),
    [
        (
            replace(ASKED, bios_co=((0, -5), (1, -7))),
            CFG,
            "CO already set on the 2 tuned cores (-5 to -7); the tuner replaces it until the next reboot.",
        ),
        (
            replace(ASKED, bios_co=((0, 5), (1, 0))),
            CFG,
            "CO already set on 1 of the 2 tuned cores (5); the tuner replaces it until the next reboot.",
        ),
        (
            replace(ASKED, setup=(("bios", "A"), ("curve_shaper", SHAPER_SET))),
            CFG,
            "Curve Shaper is not 0 (Low -13/-11/-6, Medium -13/-9/-6, High -7/-5/-2);"
            " the values found hold only with it.",
        ),
        (
            replace(ASKED, bios_co=((0, 0), (1, -31))),
            replace(CFG, selected=(0,)),
            "Core 1 is not tuned and keeps its CO (-31).",
        ),
        (
            replace(
                ASKED,
                newest=newest(base_co=((0, -10), (1, 0))),
                setup=(("bios", "B"), ("python", "3.14")),
                power=(("platform profile", "power-saver"),),
            ),
            CFG,
            "Changed since session 3: BIOS A to B, power profile balanced to power-saver, CO on core 0 -10 to 0.",
        ),
        (
            replace(ASKED, newest=newest(base_co=((0, None),))),
            CFG,
            "Changed since session 3: CO on core 0 unread to 0, core 1 unread to 0.",
        ),
        (replace(ASKED, newest_unread=3), CFG, "Session 3 could not be read, so changes since it are unknown."),
    ],
    ids=["tuned", "some-tuned", "shaper", "untuned", "setup", "co-unread", "newest-unread"],
)
def test_a_start_asks_first_naming_what_it_starts_over_in_short_lines(world, cfg, line):
    assert asked(world, cfg) == ("Starts every core from 0.", line)


@pytest.mark.req("L01.15.zero", "L01.15.changed")
@pytest.mark.parametrize(
    "world",
    [
        ASKED,
        replace(ASKED, newest=newest()),
        replace(ASKED, newest=newest(), setup=(("bios", "A"), ("python", "3.14"))),
        replace(ASKED, setup=(("bios", "A"), ("curve_shaper", "Min 0/0/0, Low 0/0/0"))),
        replace(ASKED, bios_co=((0, 0), (1, None)), cpus_of=((0, (0, 1)), (1, (2, 3)))),
    ],
    ids=["first", "same", "recorded-only", "shaper-at-0", "untuned-unread"],
)
def test_a_start_over_nothing_to_name_asks_nothing(world):
    result = transition(SessionState(), Start(replace(CFG, selected=(0,)), 4, 0, False), world)
    assert result.refused is None
    assert result.asks == ()
    assert result.state.session_id == 4


@pytest.mark.req("L01.c.ack", "L01.15.setup")
def test_an_acknowledged_start_logs_the_lines_it_was_started_over():
    world = replace(ASKED, bios_co=((0, -5), (1, -7)), newest=newest(((0, -5), (1, -7)), (("bios", "B"),)))
    result = transition(SessionState(), Start(CFG, 4, 0, True), world)
    said = [(effect.kind, effect.text) for effect in result.effects if isinstance(effect, Announce)]
    assert ("starts", "every core from 0") in said
    assert (
        "acknowledged",
        "CO already set on the 2 tuned cores (-5 to -7); the tuner replaces it until the next reboot."
        " Changed since session 3: BIOS B to A.",
    ) in said


@pytest.mark.req("L17.d.readback")
def test_a_sleep_before_the_final_values_are_applied_writes_every_one_of_them_again():
    fake = fresh(2, [-3, -2], 1, max_offset=-5, k_1t=1)
    start(fake)
    while fake.state.flow.stage is not Stage.FINALIZE:
        fake.deliver() if fake.worker is not None else fake.fire()
    final = {r.core: r.value for r in fake.state.cores}
    fake.resident = dict(final)
    fake.co = dict(fake.bios)
    fake.gap_grew = True
    fake.fire()
    fake.fire()
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert {core: fake.co[core] for core in final} == final


@pytest.mark.req("L17.d.readback")
def test_without_a_sleep_a_final_value_the_core_already_holds_is_not_written_again():
    fake = fresh(2, [-3, -2], 1, max_offset=-5, k_1t=1)
    start(fake)
    while fake.state.flow.stage is not Stage.FINALIZE:
        fake.deliver() if fake.worker is not None else fake.fire()
    final = {r.core: r.value for r in fake.state.cores}
    fake.resident = {**final, 1: 0}
    fake.co.update(fake.resident)
    applied = transition(fake.state, ContinuationDue(fake.timer[0]), fake.world())
    assert [(e.core, e.value) for e in applied.effects if type(e).__name__ == "WriteCO"] == [(1, final[1])]


@pytest.mark.parametrize(
    ("slept", "theirs"),
    [(False, -9), (True, -9), (False, -4)],
    ids=["awake", "asleep", "awake, the value the boot set"],
)
@pytest.mark.req("L17.d.clean", "ENTRY_READS.3", "VERDICT.sleep")
def test_a_co_another_tool_writes_in_any_wait_of_a_session_is_found_before_the_tuner_writes(slept, theirs):
    fake = fresh(2, [-3, -2], 1, bios=-4, max_offset=-5, k_1t=1)
    start(fake)
    waits = []
    while fake.state.lifecycle is Lifecycle.RUNNING:
        if fake.timer is not None:
            then = copy.deepcopy(fake)
            then.co[0] = theirs
            then.outside.add(0)
            while then.state.lifecycle is Lifecycle.RUNNING:
                then.gap_grew = slept
                then.fire()
            assert (then.state.pause.reason, then.state.pause.cores, then.co[0]) == (
                PauseReason.OUTSIDE_WRITE,
                (0,),
                theirs,
            )
            waits.append(fake.state.flow.stage)
        fake.progress()
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert {Stage.SEARCH, Stage.LIVE1, Stage.TIGHTEN, Stage.FINALIZE} <= set(waits)


@pytest.mark.parametrize("core", [0, 1])
@pytest.mark.req("ENTRY_READS.3", "VERDICT.sleep", "G7.slept")
def test_a_co_another_tool_writes_after_a_test_the_machine_slept_through_is_found_before_the_next_test_writes(core):
    fake = fresh(2, [-3, -2], 1, max_offset=-5, k_1t=1)
    start(fake)
    while fake.worker is None:
        fake.fire()
    fake.deliver(Report(Group.SLEPT, 1.0))
    then = copy.deepcopy(fake)
    then.gap_grew = True
    then.fire()
    assert (then.state.lifecycle, then.worker is None) == (Lifecycle.RUNNING, False)
    fake.co[core] = -9
    fake.outside.add(core)
    fake.gap_grew = True
    fake.fire()
    assert (fake.state.pause.reason, fake.state.pause.cores, fake.co[core]) == (PauseReason.OUTSIDE_WRITE, (core,), -9)


@pytest.mark.parametrize("slept", [False, True, "taken back"])
@pytest.mark.req("L17.d.readback", "VERDICT.49", "VERDICT.sleep")
def test_a_co_another_tool_writes_after_the_final_values_pauses_the_session_instead_of_completing_it(slept):
    fake = fresh(2, [-3, -2], 1, max_offset=-5, k_1t=1)
    start(fake)
    while not (fake.state.flow.stage is Stage.FINALIZE and fake.state.flow.applied):
        fake.deliver() if fake.worker is not None else fake.fire()
    final = {r.core: r.value for r in fake.state.cores}
    fake.co[0] = -9
    fake.outside.add(0)
    taken_back, slept = slept == "taken back", slept is True
    fake.gap_grew = slept
    fake.fire()
    assert (fake.state.lifecycle, fake.state.pause.reason, fake.state.pause.cores) == (
        Lifecycle.PAUSED,
        PauseReason.OUTSIDE_WRITE,
        (0,),
    )
    assert fake.state.pause.detail.endswith(" to -9")
    assert fake.co[0] == -9
    fake.post(Resume(fake.state.session_id))
    assert (fake.state.lifecycle, fake.state.pause.reason, fake.co[0]) == (
        Lifecycle.PAUSED,
        PauseReason.OUTSIDE_WRITE,
        -9,
    )
    if not taken_back:
        fake.co[0] = final[0]
        fake.outside.discard(0)
    fake.post(Resume(fake.state.session_id, take_back=taken_back))
    assert ("taken_back: " in "".join(fake.log)) is taken_back
    while fake.state.lifecycle is Lifecycle.RUNNING:
        fake.fire()
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert {core: fake.co[core] for core in final} == final


@pytest.mark.req("L17.d.readback", "VERDICT.sleep")
def test_final_values_a_sleep_reset_pause_the_session_and_a_plain_resume_writes_them_again_and_completes():
    fake = fresh(2, [-3, -2], 1, max_offset=-5, k_1t=1)
    start(fake)
    while not (fake.state.flow.stage is Stage.FINALIZE and fake.state.flow.applied):
        fake.deliver() if fake.worker is not None else fake.fire()
    final = {r.core: r.value for r in fake.state.cores}
    fake.co, fake.gap_grew = dict(fake.bios), True
    fake.fire()
    assert (fake.state.lifecycle, fake.state.pause.reason) == (Lifecycle.PAUSED, PauseReason.OUTSIDE_WRITE)
    fake.post(Resume(fake.state.session_id))
    while fake.state.lifecycle is Lifecycle.RUNNING:
        fake.fire()
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert ({core: fake.co[core] for core in final}, "taken_back: " in "".join(fake.log)) == (final, False)
    assert fake.log[-1] == f"completed: final values 0: {final[0]}, 1: {final[1]}"


@pytest.mark.req("L01.G11")
def test_a_first_commit_that_fails_at_start_leaves_no_session_and_writes_nothing():
    fake = fresh(2, [-3, -2], 1, bios=-4, max_offset=-5, k_1t=1)
    fake.faults.fail_commits = 1
    start(fake)
    assert (fake.state.lifecycle, fake.state.session_id, fake.db) == (Lifecycle.IDLE, None, None)
    assert fake.co == {0: -4, 1: -4}
    assert fake.log[-1] == "database_failed: injected database failure; session 1 was not started"


@pytest.mark.req("ORDER.single", "L05.c.single")
@pytest.mark.parametrize(
    ("selected", "named"),
    [((1,), "session 1, 1 core, not interleaved"), ((0, 1), "session 1, 2 cores, sequential order")],
)
def test_start_names_a_one_core_selection_as_not_interleaved(selected, named):
    result = transition(SessionState(), Start(replace(CFG, selected=selected), 1, 0, True), LAYOUT)
    assert ("started", named) in [
        (effect.kind, effect.text) for effect in result.effects if type(effect).__name__ == "Announce"
    ]


def quarantined(cores: tuple[CoreRecord, ...], proven: tuple[tuple[int, tuple[int, ...]], ...]) -> World:
    fake = running_fake()
    held = tuple(replace(rec, core=core, in_test=True) for core, rec in zip((0, 1), cores, strict=True))
    row = replace(stored(replace(fake.state, cores=held, resume_streak=3)), status="quarantined", flow=None)
    return replace(LAYOUT, stored=row, proven=proven)


def re_engaged(world: World):
    asked = Resume(1, reengage=True)
    assert transition(SessionState(), asked, world).effects == (ReadCrashEvidence(asked),)
    reads = tuple((core, 0) for core, _ in world.cpus_of)
    return transition(SessionState(), CrashEvidenceRead(asked, False, True, False, co_now=reads), world)


STOCK_CORE = CoreRecord(1, Phase.COARSE, value=-5, fb=-10)


@pytest.mark.req("L18.b.quarantine", "L18.d.8.reengage", "L18.d.8.reengage.proof")
@pytest.mark.parametrize(
    ("record", "survived", "after"),
    [
        pytest.param(
            CoreRecord(0, Phase.PROVEN, value=-9, fb=-12, count=2), (-8, -9), (Phase.PROVEN, -9, None), id="proven"
        ),
        pytest.param(
            CoreRecord(0, Phase.PROVEN, value=-9, fb=-12, count=2),
            (-8, -6),
            (Phase.PROVE, -5, None),
            id="proven at a value that never survived",
        ),
        pytest.param(
            CoreRecord(0, Phase.PROVEN, value=-12, fb=-12, count=2),
            (-12, -10),
            (Phase.PROVE, -7, None),
            id="proven at its fail bound",
        ),
        pytest.param(
            CoreRecord(0, Phase.PROVE, value=-9, fb=-12, count=1),
            (-14, -9, -10),
            (Phase.PROVE, -6, None),
            id="still proving",
        ),
        pytest.param(
            CoreRecord(0, Phase.COARSE, value=-10, best=-5, walk_tests=1), (-5,), (Phase.PROVE, -2, None), id="walking"
        ),
        pytest.param(
            CoreRecord(0, Phase.FINE, value=-3, fb=-4, best=-2, walk_tests=2),
            (-2,),
            (Phase.PROVE, -1, 0),
            id="landing at stock",
        ),
        pytest.param(
            CoreRecord(0, Phase.PROVE, value=-9, fb=-12, count=1),
            (-14, 0),
            (Phase.NOT_STARTED, 0, None),
            id="nothing survived above its bound",
        ),
        pytest.param(
            CoreRecord(0, Phase.PROVEN, value=0, fb=-3, count=2), (0,), (Phase.PROVEN, 0, None), id="proven at stock"
        ),
    ],
)
def test_a_reengage_keeps_only_a_proven_core_at_a_survived_value_and_proves_every_other_one_again(
    record, survived, after
):
    world = quarantined((record, STOCK_CORE), ((0, survived), (1, ())))
    result = re_engaged(world)
    first, second = result.state.cores
    assert (first.phase, first.value, first.reclaim_floor) == after
    assert (first.count, first.in_test, first.skipped, first.fb) == (0, False, None, record.fb)
    assert (second.phase, second.value, second.start, second.count) == (Phase.NOT_STARTED, 0, 0, 0)
    assert (result.state.flow.stage, result.state.flow.klass) == (Stage.SEARCH, Klass.T1)


@pytest.mark.req("L18.d.8.reengage.proof")
def test_a_crash_one_step_below_stock_lands_at_stock_since_its_new_fail_bound_bars_the_step_below():
    landed = search.on_crash(CoreRecord(0, Phase.PROVE, value=-1, count=1), CFG).record
    assert (landed.phase, landed.value, landed.fb, landed.reclaim_floor) == (Phase.PROVEN, 0, -1, None)
    deeper = search.on_crash(CoreRecord(0, Phase.PROVE, value=-2, count=1), CFG).record
    assert (deeper.value, deeper.fb, deeper.reclaim_floor) == (-1, -2, 0)


@pytest.mark.req("L18.b.quarantine", "L18.d.8.reengage", "L18.d.8.reengage.proof")
def test_a_reengage_names_the_value_each_core_goes_on_from():
    proven = CoreRecord(0, Phase.PROVEN, value=-9, fb=-12, count=2)
    world = quarantined((proven, replace(proven, phase=Phase.PROVE)), ((0, (-9,)), (1, (-8, -9))))
    assert refusal(SessionState(), Resume(1, reengage=True), replace(world, preflight_refusal="no kmsg")) == "no kmsg"
    result = re_engaged(world)
    store, notice = first_and_first_said(result)
    assert (result.state.resume_streak, type(store)) == (0, Commit)
    assert (notice.kind, notice.text) == (
        "reengaged",
        "session 1 re-engaged on proven ground: core 0 at -9 (proven), core 1 proves -5 (backed off from -8)",
    )


@pytest.mark.req("K12.reclaim.reengage")
def test_a_reengage_drops_a_reclaim_in_progress_with_the_rest_of_the_search_position():
    fake = running_fake()
    reclaiming = {"phase": Phase.PROVE, "value": -10, "fb": -12, "skipped": -12, "reclaim_floor": -9, "count": 1}
    cores = tuple(replace(rec, **reclaiming) for rec in fake.state.cores)
    row = replace(stored(replace(fake.state, cores=cores, resume_streak=3)), status="quarantined", flow=None)
    world = replace(LAYOUT, stored=row, proven=((0, (-8, -9)), (1, ())))
    first, second = re_engaged(world).state.cores
    assert (first.phase, first.value, first.skipped, first.reclaim_floor) == (Phase.PROVE, -5, None, None)
    failed = search.on_fail(first, CFG, Klass.T1, 60.0).record
    assert (failed.phase, failed.value, failed.fb) == (Phase.PROVE, -4, -5)
    hung = search.on_crash(search.resolve_start(second, CFG), CFG).record
    assert (hung.phase, hung.value, hung.fb) == (Phase.PROVE, -2, -5)
    plain = replace(row, cores=tuple(replace(rec, skipped=None, reclaim_floor=None) for rec in row.cores))
    none_in_progress = re_engaged(replace(world, stored=plain))
    assert none_in_progress.state.cores == (first, second)


@pytest.mark.req("L18.b.quarantine", "L18.d.8.reengage")
def test_a_session_quarantined_by_three_crashes_runs_again_only_when_reengaged():
    fake = fresh(2, [-40, -6], 1, max_offset=-40, k_1t=2, wait_between_cores_s=0.0, starts=((0, -30),))
    start(fake)
    while fake.state.lifecycle is not Lifecycle.QUARANTINED:
        while fake.worker is None:
            assert fake.progress()
        fake.crash()
        fake.post(Resume(1))
    assert "--reengage" in refusal(SessionState(), Resume(1), fake.world())
    fake.state = SessionState()
    fake.post(Resume(1, reengage=True))
    while fake.worker is None:
        assert fake.progress()
    assert fake.state.lifecycle is Lifecycle.RUNNING
    assert fake.state.resume_streak == 0


@pytest.mark.req("L18.d.8.reengage.proof", "L05.explorer")
def test_a_walk_value_that_only_survived_is_proven_alone_before_a_reengaged_session_completes():
    fake = fresh(2, [-12, -6], 1, max_offset=-20, k_1t=3, k_2t=1, wait_between_cores_s=0.0)
    start(fake)
    while not any(value for values in fake.proven.values() for value in values):
        assert fake.progress()
    walked = {core: value for core, values in fake.proven.items() for value in values if value}
    for _ in range(3):
        while fake.worker is None:
            assert fake.progress()
        fake.crash()
        fake.post(Resume(1))
    assert fake.state.lifecycle is Lifecycle.QUARANTINED
    passed = [
        n for (klass, _, core, value), n in fake.passes.items() if klass is Klass.T1 and walked.get(core) == value
    ]
    assert passed == [1]
    fake.new_process()
    fake.post(Resume(1, reengage=True))
    run_to_rest(fake, 50_000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED


KERNEL_K1 = (("bios", "A"), ("kernel", "K1"), ("microcode", "M1"))
KERNEL_K2 = (("bios", "A"), ("kernel", "K2"), ("microcode", "M1"))
BALANCED = (("platform profile", "balanced"),)


def on_kernel_k1(setup=KERNEL_K1):
    fake = fresh(
        2,
        [-3, -2],
        2,
        max_offset=-6,
        k_1t=2,
        wait_between_cores_s=0.0,
        hot_seconds=1.0,
        bisect_seconds=1.0,
        stage_seconds=(("burst", 1.0), ("warm", 1.0), ("idle", 1.0)),
        transient_window_s=1.0,
        soak_seconds=1.0,
        memory_seconds=1.0,
    )
    fake.setup, fake.power = setup, BALANCED
    start(fake)
    return fake


REACHED = {
    "steady": lambda f: f.worker is not None and f.worker.spec.stage is Stage.STEADY,
    "live1 past its first core": lambda f: (
        f.worker is not None and f.worker.spec.stage is Stage.LIVE1 and f.state.flow.live1.index >= 1
    ),
    "memory": lambda f: f.worker is not None and f.worker.spec.stage is Stage.MEMORY,
    "finalize": lambda f: f.state.lifecycle is Lifecycle.RUNNING and f.state.flow.stage is Stage.FINALIZE,
}


def progress_until(fake, until) -> None:
    for _ in range(10_000):
        if until(fake):
            return
        assert fake.progress()
    raise AssertionError(f"not reached within 10000 moves: {fake.state.lifecycle} {fake.state.flow}")


def reach(fake, where: str):
    progress_until(fake, REACHED[where])


def continued_by_hand_on_k2(fake):
    fake.post(Close())
    fake.setup = KERNEL_K2
    fake.post(Resume(1))
    assert (fake.state.session_id, fake.state.pause.reason) == (1, PauseReason.SETUP_CHANGED)
    fake.post(ContinueOnSetup(2))


def ran_until_rest(fake) -> list[tuple[int, Stage, int, int]]:
    ran, tokens = [], set()
    for _ in range(10_000):
        if fake.worker is not None and fake.worker.token not in tokens:
            tokens.add(fake.worker.token)
            spec = fake.worker.spec
            ran.append((fake.state.session_id, spec.stage, spec.core, spec.value))
        if not fake.progress():
            return ran
    raise AssertionError(f"no rest within 10000 moves: {fake.state.lifecycle} {fake.state.flow}")


@pytest.mark.req("KERNEL.final")
@pytest.mark.parametrize("where", sorted(REACHED))
def test_a_continued_session_tests_every_core_alone_on_the_new_setup_before_it_completes(where):
    fake = on_kernel_k1()
    reach(fake, where)
    continued_by_hand_on_k2(fake)
    ran = ran_until_rest(fake)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    final = {r.core: r.value for r in fake.state.cores}
    alone = {
        core for session, stage, core, value in ran if (session, stage) == (2, Stage.LIVE1) and value == final[core]
    }
    assert alone == set(final)


@pytest.mark.req("KERNEL.final")
def test_a_carried_value_that_fails_alone_on_the_new_setup_is_moved_and_proven_again_before_it_completes():
    fake = on_kernel_k1()
    reach(fake, "steady")
    continued_by_hand_on_k2(fake)
    all_core = dict(fake.edges)
    fake.edges_hot = fake.edges_transient = fake.edges_memory = all_core
    fake.edges = {**all_core, 0: -2}
    ran = ran_until_rest(fake)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert fake.state.core(0).value == -2
    caught = ran.index((2, Stage.LIVE1, 0, -3))
    assert any(stage is Stage.STEADY for _, stage, _, _ in ran[caught:])


def paused_by_the_owner_on_k1():
    fake = on_kernel_k1()
    reach(fake, "steady")
    fake.post(PauseRequest())
    assert fake.state.pause.reason is PauseReason.USER
    return fake


@pytest.mark.req("VERDICT.49")
@pytest.mark.parametrize("way", ["held in this program", "stored", "quarantined"])
def test_every_way_into_a_resume_only_asks_for_what_the_last_boot_left(way):
    fake = quarantined_by_three_crashes_of_one_value() if way == "quarantined" else paused_by_the_owner_on_k1()
    held = fake.state if way == "held in this program" else SessionState()
    resume = Resume(1, reengage=way == "quarantined", take_back=True)
    asked = transition(held, resume, fake.world())
    assert (asked.state, asked.effects) == (held, (ReadCrashEvidence(resume),))


def quarantined_by_three_crashes_of_one_value():
    fake = fresh(2, [-40, -6], 1, max_offset=-40, k_1t=2, wait_between_cores_s=0.0, starts=((0, -30),))
    start(fake)
    while fake.state.lifecycle is not Lifecycle.QUARANTINED:
        while fake.worker is None:
            assert fake.progress()
        fake.crash()
        fake.post(Resume(1))
    return fake


@pytest.mark.req("L18.c.resume")
@pytest.mark.parametrize("flag", [False, True], ids=["plain", "told to re-engage"])
@pytest.mark.parametrize("abort", [False, True], ids=["a resume", "the resume of an abort"])
@pytest.mark.parametrize("way", ["held in this program", "stored", "quarantined"])
def test_every_resume_stores_first_and_the_one_of_an_abort_writes_back_first_where_it_pauses(way, abort, flag):
    fake = quarantined_by_three_crashes_of_one_value() if way == "quarantined" else paused_by_the_owner_on_k1()
    held = fake.state if way == "held in this program" else SessionState()
    resume = Resume(1, reengage=flag, abort=abort)
    asked = transition(held, resume, fake.world())
    if way == "quarantined" and not flag:
        assert (asked.refused is not None, asked.effects) == (True, ())
        return
    unread = CrashEvidenceRead(resume, False, True, False, co_now=tuple((core, None) for core in fake.co))
    paused = transition(held, unread, fake.world())
    kinds = [type(effect) for effect in paused.effects]
    assert paused.state.pause.reason is PauseReason.SMU_READ
    assert (kinds.index(Commit) == 0, kinds.index(Commit) < kinds.index(RevertAll)) == (not abort, not abort)


@pytest.mark.req("VERDICT.49")
@pytest.mark.parametrize(
    ("setup", "where"),
    [
        (KERNEL_K2, {"asked": Resume(1, child_id=2, take_back=True), "same_boot": True}),
        (KERNEL_K1, {"asked": Resume(1, take_back=True), "same_boot": False, "marked_now": True}),
    ],
    ids=["into a child session under a new kernel", "in a boot whose writes the stored session never saw"],
)
def test_an_order_to_take_back_outside_the_boot_and_session_that_wrote_the_values_pauses_as_without_it(setup, where):
    fake = paused_by_the_owner_on_k1()
    owned = dict(fake.state.baseline)
    reads = {**dict(fake.state.base_co), **{core: value - 3 for core, value in owned.items()}}
    read = CrashEvidenceRead(
        dirty_end=False,
        was_running=False,
        co_now=tuple(sorted(reads.items())),
        expected=tuple(sorted(owned.items())),
        **where,
    )
    fake.setup = setup
    paused = transition(SessionState(), read, fake.world())
    assert (paused.state.session_id, paused.state.lifecycle) == (1, Lifecycle.PAUSED)
    assert (paused.state.pause.reason, paused.state.pause.cores) == (PauseReason.OUTSIDE_WRITE, tuple(sorted(owned)))
    assert not [effect for effect in paused.effects if isinstance(effect, (WriteCO, Supersede))]
    fake.setup = KERNEL_K1
    told = replace(read, asked=Resume(1, take_back=True), same_boot=True, marked_now=False)
    taken = transition(SessionState(), told, fake.world())
    assert taken.state.lifecycle is Lifecycle.RUNNING
    assert [effect for effect in taken.effects if isinstance(effect, WriteCO)] == [
        WriteCO(core, value) for core, value in fake.state.baseline
    ]


@pytest.mark.req("KERNEL.continue")
def test_a_resume_that_finds_only_the_kernel_changed_continues_under_it_and_supersedes_the_parent():
    fake = paused_by_the_owner_on_k1()
    parent = fake.state
    fake.setup = KERNEL_K2
    fake.post(Resume(1, child_id=2))
    child = fake.state
    assert (child.session_id, child.lifecycle, child.setup) == (2, Lifecycle.RUNNING, KERNEL_K2)
    assert (child.cores, child.flow.allcore.floors) == (parent.cores, parent.flow.allcore.floors)
    assert (set(fake.superseded), fake.db.session_id) == ({1}, 2)
    [said] = [line for line in fake.log if line.startswith("continued: ")]
    assert said == "continued: Kernel K1 to K2: continues as session 2 and retests every core."
    run_to_rest(fake, 10_000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED


@pytest.mark.req("KERNEL.pause")
@pytest.mark.parametrize(
    ("setup", "power", "child_id"),
    [
        ((("bios", "B"), ("kernel", "K2"), ("microcode", "M1")), BALANCED, 2),
        ((("bios", "A"), ("kernel", "K1"), ("microcode", "M2")), BALANCED, 2),
        (KERNEL_K2, (("platform profile", "power-saver"),), 2),
        (KERNEL_K2, BALANCED, None),
    ],
    ids=["kernel and bios", "microcode only", "kernel and power", "kernel without a child id"],
)
def test_any_other_change_with_or_without_the_kernel_still_pauses_as_setup_changed(setup, power, child_id):
    fake = paused_by_the_owner_on_k1()
    fake.setup, fake.power = setup, power
    fake.post(Resume(1, child_id=child_id))
    assert (fake.state.session_id, fake.state.lifecycle, fake.state.pause.reason) == (
        1,
        Lifecycle.PAUSED,
        PauseReason.SETUP_CHANGED,
    )
    assert (set(fake.superseded), fake.db.session_id) == (set(), 1)


def first_and_first_said(result):
    return result.effects[0], next(effect for effect in result.effects if isinstance(effect, Announce))


@pytest.mark.req("KERNEL.boot")
def test_after_a_crash_the_dead_boot_is_attributed_before_the_session_continues_on_the_new_kernel():
    fake = on_kernel_k1()
    while fake.worker is None:
        assert fake.progress()
    tested = fake.worker.spec.core
    fake.crash()
    fake.setup = KERNEL_K2
    idle = SessionState()
    read = CrashEvidenceRead(
        Resume(1, child_id=2),
        dirty_end=True,
        same_boot=False,
        was_running=True,
        end_unread="journalctl -b exited 1",
        co_now=((0, 0), (1, 0)),
    )
    result = transition(idle, read, fake.world())
    supersede, unread = first_and_first_said(result)
    assert isinstance(supersede, Supersede)
    assert (supersede.parent.session_id, supersede.child.session_id, supersede.origin) == (1, 2, "continue")
    convicted = [next(r for r in st.cores if r.core == tested) for st in (supersede.parent, supersede.child)]
    assert [r.crash_count for r in convicted] == [1, 1]
    assert unread.kind == "boot_end_unread"
    assert result.state.session_id == 2
    paused = transition(idle, replace(read, asked=Resume(1)), fake.world())
    first, said = first_and_first_said(paused)
    assert (paused.state.pause.reason, type(first), said) == (PauseReason.SETUP_CHANGED, Commit, unread)
    aborting = transition(idle, replace(read, asked=Resume(1, abort=True)), fake.world())
    kinds = [type(effect) for effect in aborting.effects]
    assert (aborting.state, first_and_first_said(aborting)[1]) == (paused.state, unread)
    assert kinds.index(RevertAll) < kinds.index(Commit)


STOCK_FAILED = (PauseReason.STOCK_UNSTABLE, "core 0 failed at its stock value", (0,))


def in_a_search_test_at_stock() -> Fake:
    fake = tiny(1, [-3])
    for move in ("fire", "deliver", "crash_writing", "resume", "fire"):
        act(fake, move)
    assert (fake.worker.spec.stage, fake.worker.spec.core, fake.worker.spec.value) == (Stage.SEARCH, 0, 0)
    return fake


@pytest.mark.req("L24.tuned_bios")
def test_the_world_tells_a_resume_in_a_new_boot_which_cores_any_session_wrote_in_it():
    fake = in_a_search_test_at_stock()
    act(fake, "crash")
    asks = ReadCrashEvidence(Resume(1))
    untouched = fake.apply(fake.state, asks)
    fake = in_a_search_test_at_stock()
    act(fake, "crash")
    fake.journaled(2, 0, -3, True)
    written = fake.apply(fake.state, asks)
    whole = tuple(sorted(fake.co.items()))
    assert (untouched.same_boot, untouched.booted, written.booted) == (False, whole, whole[1:])


@pytest.mark.req("L18.d.4.unstored", "L05.G2")
@pytest.mark.parametrize("ended", ["the machine died", "the process was killed"])
def test_a_failure_at_stock_its_test_row_holds_pauses_the_resume_as_stock_unstable(ended):
    fake = in_a_search_test_at_stock()
    fake.result_unstored(false_failure(fake.worker.spec))
    fake.crash() if ended == "the machine died" else fake.new_process()
    fake.post(Resume(1))
    pause = fake.state.pause
    assert pause is not None and (pause.reason, pause.detail, pause.cores) == STOCK_FAILED


@pytest.mark.req("VERDICT.47", "L05.G2")
def test_a_failure_at_stock_the_database_lost_pauses_the_resume_as_stock_unstable():
    fake = in_a_search_test_at_stock()
    fake.faults.fail_commits = 1
    fake.deliver(false_failure(fake.worker.spec))
    assert fake.state.pause.reason is PauseReason.DATABASE
    fake.post(Resume(1))
    pause = fake.state.pause
    assert pause is not None and (pause.reason, pause.detail, pause.cores) == STOCK_FAILED


@pytest.mark.req("L05.G2")
def test_the_harness_holds_a_stock_failure_owed_until_its_pause_is_stored():
    fake = in_a_search_test_at_stock()
    fake.faults.fail_commits = 1
    fake.deliver(false_failure(fake.worker.spec))
    assert fake.stock_fail_owed == {0}
    fake.post(Resume(1))
    assert fake.stock_fail_owed == set()


@pytest.mark.req("L05.G2")
def test_the_harness_catches_a_machine_that_stores_on_and_tests_a_core_again_whose_stock_failure_it_lost(monkeypatch):
    fake = in_a_search_test_at_stock()
    fake.faults.fail_commits = 1
    fake.deliver(false_failure(fake.worker.spec))
    monkeypatch.setattr("corecycler.tuner.machine.session._failed", lambda state, spec, report, world: (state, None))
    with pytest.raises(Broken, match="core 0 retested at stock after a stock FAIL with no STOCK_UNSTABLE pause"):
        fake.post(Resume(1))
        for _ in range(20):
            fake.progress()


@pytest.mark.req("L05.G2", "L18.c.resume")
def test_the_harness_catches_an_abort_whose_stored_resume_never_told_of_the_stock_failure(monkeypatch):
    fake = in_a_search_test_at_stock()
    act(fake, "dbfail")
    act(fake, "false_fail")
    assert (fake.state.pause.reason, fake.stock_fail_owed) == (PauseReason.DATABASE, {0})
    monkeypatch.setattr("corecycler.tuner.machine.session._failed", lambda state, spec, report, world: (state, None))
    with pytest.raises(Broken, match="retested at stock after a stock FAIL"):
        act(fake, "abort")
        act(fake, "resume")
        for _ in range(20):
            fake.progress()


@pytest.mark.req("L05.G2", "L18.c.resume")
def test_the_harness_lets_an_abort_whose_resume_could_not_store_forget_the_stock_failure_the_database_lost():
    fake = in_a_search_test_at_stock()
    for move in ("dbfail", "false_fail", "dbfail", "abort"):
        act(fake, move)
    assert (fake.db.status, fake.stock_fail_owed) == ("aborted", set())
    act(fake, "resume")
    while fake.worker is None:
        assert fake.progress()
    assert (fake.worker.spec.core, fake.worker.spec.value) == (0, 0)


ABORTED_WHERE = {
    "at once": lambda f: True,
    "in its final pass": lambda f: (
        f.worker is not None and f.state.flow.live1 is not None and f.state.flow.live1.back is Stage.FINALIZE
    ),
    "after its final pass": lambda f: f.state.flow.stage is Stage.FINALIZE and f.state.flow.applied,
}


@pytest.mark.req("KERNEL.final")
@pytest.mark.parametrize("how", ["by hand", "by itself"])
@pytest.mark.parametrize(
    ("where", "status"),
    [("at once", "aborted"), ("in its final pass", "aborted"), ("after its final pass", "completed")],
)
def test_a_validation_continued_onto_a_new_setup_stays_completed_on_abort_only_once_its_final_pass_ended(
    how, where, status
):
    fake = on_kernel_k1()
    run_to_rest(fake, 10_000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    fake.setup = KERNEL_K2
    fake.post(ValidateProfile(1))
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    fake.post(Resume(1, child_id=2) if how == "by itself" else ContinueOnSetup(2))
    assert (fake.state.session_id, fake.state.lifecycle) == (2, Lifecycle.RUNNING)
    progress_until(fake, ABORTED_WHERE[where])
    fake.post(Abort())
    assert (fake.db.session_id, fake.db.status) == (2, status)


def kernel_moved_while_away(fake) -> None:
    fake.reboot()
    fake.setup = KERNEL_K2
    fake.post(ValidateProfile(1))
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED


def microcode_unread_while_away(fake) -> None:
    fake.reboot()
    fake.setup = (("bios", "A"), ("kernel", "K1"), ("microcode", "unreadable: gone"))
    fake.post(ValidateProfile(1))
    assert fake.state.lifecycle is Lifecycle.PAUSED


def power_moved_while_running(fake) -> None:
    fake.post(ValidateProfile(1))
    progress_until(fake, lambda f: f.worker is not None)
    fake.power = (("platform profile", "power-saver"),)


@pytest.mark.req("L30.e.moved")
@pytest.mark.parametrize(
    ("away", "moved"),
    [
        pytest.param(kernel_moved_while_away, "since kernel K1 to K2", id="the kernel moved before the validation"),
        pytest.param(
            microcode_unread_while_away, "since the microcode could not be read", id="a fact became unreadable"
        ),
        pytest.param(power_moved_while_running, "power-saver", id="the power moved while it ran"),
        pytest.param(None, None, id="nothing moved"),
    ],
)
def test_an_abort_of_an_unmoved_validation_sends_its_values_back_only_onto_the_setup_it_was_proven_on(away, moved):
    fake = on_kernel_k1()
    run_to_rest(fake, 10_000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    finals = {r.core: r.value for r in fake.state.cores}
    if away is None:
        fake.post(ValidateProfile(1))
    else:
        away(fake)
    if moved is not None:
        fake.co[0] -= 1
    journaled = fake.journal_seq
    fake.post(Abort())
    assert (fake.state.lifecycle, fake.db.status) == (Lifecycle.COMPLETED, "completed")
    assert {r.core: r.value for r in fake.db.cores} == finals
    assert fake.journal_seq == journaled + len(finals)
    said = fake.log[-1]
    if moved is None:
        assert fake.co == finals
        assert said == "completed: validation aborted; the session stays completed and its values are sent back"
    else:
        assert fake.co == fake.bios
        stays = "completed: validation aborted; the session stays completed and its values stay off the cores, "
        assert said.startswith(stays)
        assert moved in said


@pytest.mark.req("KERNEL.final")
@pytest.mark.parametrize("memory_fails", [False, True])
def test_a_session_never_continued_runs_no_final_pass(memory_fails):
    fake = on_kernel_k1()
    if memory_fails:
        fake.edges_memory = {0: -2, 1: -1}
    backs = set()
    for _ in range(10_000):
        if fake.worker is not None and fake.state.flow.live1 is not None:
            backs.add(fake.state.flow.live1.back)
        if not fake.progress():
            break
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert Stage.FINALIZE not in backs
    assert (Stage.MEMORY in backs) is memory_fails


KERNEL_K3 = (("bios", "A"), ("kernel", "K3"), ("microcode", "M1"))
BIOS_B_ON_K2 = (("bios", "B"), ("kernel", "K2"), ("microcode", "M1"))


def in_the_final_pass_past_its_first_core(f) -> bool:
    flow = f.state.flow
    return (
        f.worker is not None
        and flow is not None
        and flow.live1 is not None
        and flow.live1.back is Stage.FINALIZE
        and flow.live1.index >= 1
    )


@pytest.mark.req("KERNEL.final")
@pytest.mark.parametrize("how", ["by hand", "by itself"])
def test_a_session_continued_again_in_its_final_pass_tests_every_core_alone_on_the_newest_setup(how):
    fake = on_kernel_k1()
    reach(fake, "steady")
    fake.post(Close())
    fake.setup = KERNEL_K2
    fake.post(Resume(1, child_id=2))
    progress_until(fake, in_the_final_pass_past_its_first_core)
    fake.post(Close())
    if how == "by itself":
        fake.setup = KERNEL_K3
        fake.post(Resume(2, child_id=3))
    else:
        fake.setup = BIOS_B_ON_K2
        fake.post(Resume(2))
        fake.post(ContinueOnSetup(3))
    assert (fake.state.session_id, fake.state.lifecycle) == (3, Lifecycle.RUNNING)
    ran = ran_until_rest(fake)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    final = {r.core: r.value for r in fake.state.cores}
    alone = {
        core for session, stage, core, value in ran if (session, stage) == (3, Stage.LIVE1) and value == final[core]
    }
    assert alone == set(final)


@pytest.mark.req("KERNEL.pause")
@pytest.mark.parametrize(
    ("was", "now"),
    [
        ("7.2.11 build abc", "7.2.11 build unreadable: Permission denied"),
        ("7.2.11 build unreadable: Permission denied", "7.2.11 build abc"),
        ("7.2.11 build abc", "7.2.11 build id absent"),
        (None, "7.2.11 build abc"),
    ],
    ids=["unreadable now", "unreadable then", "no build id now", "no kernel recorded"],
)
def test_a_kernel_change_that_cannot_be_read_in_full_pauses_instead_of_continuing(was, now):
    recorded = (("bios", "A"), ("microcode", "M1"), *((("kernel", was),) if was is not None else ()))
    fake = on_kernel_k1(tuple(sorted(recorded)))
    reach(fake, "steady")
    fake.post(PauseRequest())
    fake.setup = (("bios", "A"), ("kernel", now), ("microcode", "M1"))
    fake.post(Resume(1, child_id=2))
    assert (fake.state.session_id, fake.state.lifecycle, fake.state.pause.reason) == (
        1,
        Lifecycle.PAUSED,
        PauseReason.SETUP_CHANGED,
    )
    assert set(fake.superseded) == set()


def four_cores_in_their_final_pass_on_k2():
    fake = fresh(
        4,
        [-3, -3, -2, -2],
        2,
        max_offset=-6,
        k_1t=2,
        wait_between_cores_s=0.0,
        hot_seconds=1.0,
        bisect_seconds=1.0,
        stage_seconds=(("burst", 1.0), ("warm", 1.0), ("idle", 1.0)),
        transient_window_s=1.0,
        soak_seconds=1.0,
        memory_seconds=1.0,
    )
    fake.setup, fake.power = KERNEL_K1, BALANCED
    start(fake)
    reach(fake, "steady")
    fake.post(Close())
    fake.setup = KERNEL_K2
    fake.post(Resume(1, child_id=2))
    return fake


def bisecting_a_pair(f) -> bool:
    return (
        f.worker is not None
        and f.worker.spec.stage is Stage.BISECT
        and len(bisect.current_group(f.state.flow.bisect)) == 2
    )


@pytest.mark.req("KERNEL.final")
@pytest.mark.parametrize("next_boot", ["the same kernel", "a new kernel"])
def test_a_crash_bisection_begun_in_the_final_pass_is_kept_across_a_continue_and_moves_the_group(next_boot):
    fake = four_cores_in_their_final_pass_on_k2()
    progress_until(
        fake,
        lambda f: f.worker is not None and f.state.flow.live1 is not None and f.state.flow.live1.back is Stage.FINALIZE,
    )
    at_the_crash = {r.core: r.value for r in fake.state.cores}
    fake.crash()
    fake.post(Resume(2))
    progress_until(fake, bisecting_a_pair)
    group = bisect.current_group(fake.state.flow.bisect)
    fake.crash()
    if next_boot == "a new kernel":
        fake.setup = KERNEL_K3
        fake.post(Resume(2, child_id=3))
    else:
        fake.post(Resume(2))
    run_to_rest(fake, 20_000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert [fake.state.core(core).value > at_the_crash[core] for core in group] == [True] * len(group)


def paused_lines(fake) -> list[str]:
    effects = transition(fake.state, Close(), fake.world()).effects
    return [effect.text for effect in effects if isinstance(effect, Announce) and effect.kind == "paused"]


@pytest.mark.req("EVENTS.paused")
def test_a_stop_says_it_paused_the_session_and_leaves_the_reason_of_one_that_was_paused_already():
    fake = tiny(2, [-3, -3])
    progress_until(fake, lambda f: f.worker is not None)
    assert (fake.state.lifecycle, paused_lines(fake)) == (Lifecycle.RUNNING, ["user: stopped"])
    fake.post(PauseRequest())
    assert (fake.state.lifecycle, paused_lines(fake)) == (Lifecycle.PAUSING, ["user: stopped"])
    fake.deliver()
    assert (fake.state.lifecycle, paused_lines(fake)) == (Lifecycle.PAUSED, [])


@pytest.mark.req("KERNEL.final")
@pytest.mark.parametrize("left", ["by a crash in a pair", "closed"])
def test_a_child_continued_in_a_crash_bisection_of_the_final_pass_tests_every_core_alone(left):
    fake = four_cores_in_their_final_pass_on_k2()
    progress_until(
        fake,
        lambda f: (
            f.worker is not None
            and f.state.flow.live1 is not None
            and f.state.flow.live1.back is Stage.FINALIZE
            and f.state.flow.live1.index >= 2
        ),
    )
    fake.crash()
    fake.post(Resume(2))
    progress_until(fake, bisecting_a_pair)
    if left == "closed":
        fake.post(Close())
    else:
        fake.crash()
    fake.setup = KERNEL_K3
    fake.post(Resume(2, child_id=3))
    assert fake.state.session_id == 3
    ran = ran_until_rest(fake)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    final = {r.core: r.value for r in fake.state.cores}
    alone = {
        core for session, stage, core, value in ran if (session, stage) == (3, Stage.LIVE1) and value == final[core]
    }
    assert alone == set(final)


@pytest.mark.req("L24.power", "T22.F13")
def test_a_setup_and_a_power_change_found_together_pause_once_and_a_choice_waits_for_the_power():
    fake = running_fake()
    fake.post(PauseRequest())
    while fake.state.lifecycle is not Lifecycle.PAUSED:
        assert fake.progress()
    fake.setup = (("bios", "B"),)
    fake.power = (("platform profile", "power-saver"),)
    fake.post(Resume(1))
    assert fake.state.pause.detail == ("BIOS A to B, power profile balanced to power-saver. Put the power back first.")
    for choice in (ContinueOnSetup(2), RestartOnSetup(2, acknowledged=True)):
        assert transition(fake.state, choice, fake.world()).refused == "Put the power back first."
    fake.power = BALANCED
    assert transition(fake.state, ContinueOnSetup(2), fake.world()).refused is None


@pytest.mark.req("G12.live")
@pytest.mark.parametrize(
    ("name", "value", "named"),
    [("curve_shaper", "Min 0/0/0, Low -3/-2/-1", "Curve Shaper"), ("pbo", "ppt 230.0", "PBO")],
)
def test_a_setup_fact_moved_while_the_session_runs_pauses_before_the_next_test_starts(name, value, named):
    fake = running_fake()
    first = fake.worker
    fake.setup = tuple(sorted({**dict(fake.setup), name: value}.items()))
    while fake.state.lifecycle is Lifecycle.RUNNING and fake.worker in (None, first):
        assert fake.progress()
    assert (fake.state.pause.reason, fake.state.pause.detail) == (
        PauseReason.SETUP_CHANGED,
        f"{named}. Put it back and Resume, or Continue or Restart.",
    )


SHAPED_NOW = ("curve_shaper", "Min 0/0/0, Low -30/-27/-12")
SHAPER_UNREAD = ("curve_shaper", "unreadable: the SMU refused the read or its band check failed")


@pytest.mark.req("G12.live")
def test_a_setup_another_tool_changes_before_the_final_values_complete_pauses_instead_of_completing():
    fake = fresh(2, [-3, -2], 1, max_offset=-5, k_1t=1)
    start(fake)
    while not (fake.state.flow.stage is Stage.FINALIZE and fake.state.flow.applied):
        fake.deliver() if fake.worker is not None else fake.fire()
    recorded = fake.setup
    fake.setup = tuple(sorted((*recorded, SHAPED_NOW)))
    fake.fire()
    assert (fake.state.lifecycle, fake.state.pause.reason) == (Lifecycle.PAUSED, PauseReason.SETUP_CHANGED)
    assert fake.state.pause.detail == "Curve Shaper. Put it back and Resume, or Continue or Restart."
    fake.setup = recorded
    fake.post(Resume(fake.state.session_id))
    while fake.state.lifecycle is Lifecycle.RUNNING:
        assert fake.progress()
    assert fake.state.lifecycle is Lifecycle.COMPLETED


@pytest.mark.req("G12.live")
def test_a_setup_changed_while_a_test_runs_pauses_when_it_reports_and_keeps_no_verdict_from_it():
    fake = running_fake()
    fake.fire()
    running = fake.state
    assert isinstance(running.slot, InFlight)
    fake.setup = tuple(sorted((*fake.setup, SHAPED_NOW)))
    fake.deliver(Report(Group.SILICON, 1.0))
    assert (fake.state.pause.reason, fake.state.pause.detail) == (
        PauseReason.SETUP_CHANGED,
        "Curve Shaper. Put it back and Resume, or Continue or Restart.",
    )
    assert fake.state.cores == tuple(replace(r, in_test=False) for r in running.cores)
    assert fake.state.flow == replace(running.flow, applied=False, owed=running.slot.spec.core)


@pytest.mark.req("G12.live")
def test_a_setup_fact_that_cannot_be_read_pauses_as_a_read_failure_and_is_never_taken_as_the_new_setup():
    fake = running_fake()
    fake.setup = tuple(sorted((*fake.setup, SHAPER_UNREAD)))
    fake.fire()
    assert (fake.state.pause.reason, fake.state.pause.detail) == (
        PauseReason.SMU_READ,
        "the Curve Shaper could not be read",
    )
    moved = paused_on_a_new_setup()
    moved.setup = tuple(sorted((*moved.setup, SHAPER_UNREAD)))
    for choice in (ContinueOnSetup(2), RestartOnSetup(2, acknowledged=True)):
        refused = transition(moved.state, choice, moved.world()).refused
        assert refused == "the Curve Shaper could not be read: Resume once it reads"


@pytest.mark.req("G12.live", "L24.power")
def test_a_held_core_written_beside_a_setup_change_is_named_in_the_same_pause():
    reads = {0: 0, 1: 0, 2: -9}
    result = first_test_of_a_session_with_a_held_core(setup=(("bios", "B"),), co_now=tuple(sorted(reads.items())))
    assert (result.state.pause.reason, result.state.pause.cores) == (PauseReason.SETUP_CHANGED, (2,))
    assert result.state.pause.detail == (
        "BIOS absent to B, CO on core 2 -5 to -9. Put it back and Resume, or Continue or Restart."
    )


NAMED_ONCE = Announce(
    "bios_co",
    "The first CO read on tuned core 0 in this boot is not the recorded one; the tuner wrote its values again.",
)


@pytest.mark.req("L24.tuned_bios")
def test_a_tuned_core_s_moved_bios_co_is_named_at_the_first_resume_and_not_at_the_next():
    reads = {0: -7, 1: 0, 2: -5}
    first = transition(resuming_with_a_held_core(), evidence(False, reads), HELD)
    again = replace(
        first.state, lifecycle=Lifecycle.PAUSED, slot=None, pause=Pause(PauseReason.USER, "paused by the user")
    )
    second = transition(again, evidence(False, reads), HELD)
    assert (NAMED_ONCE in first.effects, NAMED_ONCE in second.effects) == (True, False)
    assert second.state.lifecycle is Lifecycle.RUNNING


NAMED_AT_A_PAUSE = Announce("bios_co", "The first CO read on tuned core 0 in this boot is not the recorded one.")


@pytest.mark.req("L24.tuned_bios")
def test_a_tuned_core_s_moved_bios_co_is_recorded_and_named_by_a_first_resume_that_pauses_and_not_at_the_next():
    reads = {0: -7, 1: 0, 2: -5}
    first = transition(resuming_with_a_held_core(), evidence(False, reads), replace(HELD, setup=(("bios", "B"),)))
    assert (first.state.pause.reason, first.state.base_co) == (PauseReason.SETUP_CHANGED, ((0, -7), (1, 0), (2, -5)))
    assert (NAMED_AT_A_PAUSE in first.effects, NAMED_ONCE in first.effects) == (True, False)
    again = replace(first.state, pause=Pause(PauseReason.USER, "paused by the user"))
    second = transition(again, evidence(True, {0: 0, 1: 0, 2: -5}, {0: 0, 1: 0}), HELD)
    assert second.state.lifecycle is Lifecycle.RUNNING
    assert not any(isinstance(effect, Announce) and effect.kind == "bios_co" for effect in second.effects)


def named_as_booted_anew(result) -> list[str]:
    return [effect.text for effect in result.effects if isinstance(effect, Announce) and effect.kind == "bios_co"]


@pytest.mark.req("L24.tuned_bios")
@pytest.mark.parametrize(
    ("new_boot", "marked", "reads", "reason", "recorded", "named"),
    [
        (True, False, {0: -7, 1: 0, 2: None}, PauseReason.SMU_READ, ((0, -7), (1, 0), (2, -5)), ["core 0"]),
        (True, False, {0: None, 1: -3, 2: -5}, PauseReason.SMU_READ, ((0, 0), (1, -3), (2, -5)), ["core 1"]),
        (True, False, {0: -7, 1: -3, 2: -9}, PauseReason.SETUP_CHANGED, ((0, -7), (1, -3), (2, -5)), ["cores 0, 1"]),
        (True, False, {0: 0, 1: 0, 2: None}, PauseReason.SMU_READ, ((0, 0), (1, 0), (2, -5)), []),
        (False, False, {0: -7, 1: 0, 2: -5}, PauseReason.OUTSIDE_WRITE, ((0, 0), (1, 0), (2, -5)), []),
        (True, True, {0: -3, 1: 0, 2: -5}, PauseReason.OUTSIDE_WRITE, ((0, 0), (1, 0), (2, -5)), []),
    ],
    ids=[
        "a held core unread",
        "a tuned core unread",
        "a held core moved too",
        "no tuned core moved",
        "the same boot",
        "a boot whose stock marker says the tuner wrote the cores",
    ],
)
def test_a_first_resume_that_pauses_records_only_the_co_a_tuned_core_booted_with(
    new_boot, marked, reads, reason, recorded, named
):
    result = transition(resuming_with_a_held_core(), evidence(not new_boot, reads, marked=marked), HELD)
    assert (result.state.pause.reason, result.state.base_co) == (reason, recorded)
    said = [f"The first CO read on tuned {cores} in this boot is not the recorded one." for cores in named]
    assert named_as_booted_anew(result) == said


@pytest.mark.req("L24.tuned_bios")
def test_a_tuned_core_the_stock_marker_s_boot_left_at_0_is_not_read_as_booted_with_another_co():
    bios = ((0, -7), (1, -7), (2, -5))
    started = transition(SessionState(), Start(CFG, 1, 0, True), replace(HELD, bios_co=bios)).state
    resuming = replace(
        started, lifecycle=Lifecycle.PAUSED, slot=None, pause=Pause(PauseReason.USER, "paused by the user")
    )
    result = transition(resuming, evidence(False, {0: 0, 1: 0, 2: -5}, marked=True), replace(HELD, bios_co=bios))
    assert (result.state.lifecycle, result.state.base_co) == (Lifecycle.RUNNING, bios)
    assert named_as_booted_anew(result) == []


@pytest.mark.req("L24.tuned_bios")
def test_a_tuned_core_the_journal_shows_the_tuner_wrote_in_this_boot_is_not_read_as_booted_with_another_co():
    reads = {0: -7, 1: -4, 2: -5}
    result = transition(resuming_with_a_held_core(), evidence(False, reads, written_now=(0,)), HELD)
    assert result.state.base_co == ((0, 0), (1, -4), (2, -5))
    assert [line.split(" in this boot")[0] for line in named_as_booted_anew(result)] == [
        "The first CO read on tuned core 1"
    ]


@pytest.mark.req("L24.tuned_bios")
def test_a_resume_that_quarantines_in_a_new_boot_records_no_bios_co_and_names_none():
    fake = fresh(2, [-40, -6], 1, max_offset=-40, k_1t=2, wait_between_cores_s=0.0, starts=((0, -30),))
    start(fake)
    recorded = dict(fake.state.base_co)[0]
    crashes = 0
    while fake.state.lifecycle is not Lifecycle.QUARANTINED:
        while fake.worker is None:
            assert fake.progress()
        crashes += 1
        if crashes == 3:
            fake.bios = {**fake.bios, 0: -7}
        fake.crash()
        fake.post(Resume(1))
    assert (crashes, dict(fake.state.base_co)[0], recorded) == (3, recorded, 0)
    assert [line for line in fake.log if line.startswith("bios_co: ")] == []


@pytest.mark.req("L24.tuned_bios")
@pytest.mark.parametrize("choice", [ContinueOnSetup(2), RestartOnSetup(2, acknowledged=True)])
def test_a_child_keeps_the_bios_co_its_parent_read_of_the_cores_it_tuned_not_what_the_tuner_left_there(choice):
    bios = ((0, -7), (1, -7), (2, -5))
    started = transition(SessionState(), Start(CFG, 1, 0, True), replace(HELD, bios_co=bios)).state
    paused = replace(started, lifecycle=Lifecycle.PAUSED, slot=None, pause=Pause(PauseReason.SETUP_CHANGED, "BIOS"))
    now = replace(HELD, bios_co=((0, 0), (1, 0), (2, -5)), setup=(("bios", "B"),))
    child = transition(paused, choice, now)
    assert child.refused is None
    assert child.state.base_co == bios


@pytest.mark.req("G12.live")
def test_a_fact_kept_only_for_the_record_that_changes_while_the_session_runs_pauses_nothing():
    fake = running_fake()
    kept = (
        ("pm_table", "0x00620205"),
        ("python", "3.14.7"),
        ("qt", "6.10.1"),
        ("stress_tools", "stressapptest 3c4d"),
        ("zenpower", "0.4.0"),
    )
    fake.setup = tuple(sorted((*fake.setup, *kept)))
    fake.fire()
    assert (fake.state.pause, isinstance(fake.state.slot, InFlight)) == (None, True)
    fake.deliver(Report(Group.PASS, 1.0))
    assert fake.state.pause is None


@pytest.mark.req("L18.d.4.3clean")
def test_a_fail_verdict_the_database_lost_is_not_tested_again_after_a_clean_reboot():
    fake = tiny(3, [-4, 0, -2], 2)
    fake.fire()
    failing = fake.worker.spec
    assert (failing.core, failing.value) == (0, -5)
    fake.faults.fail_commits = 1
    fake.deliver()
    assert (fake.state.pause.reason, fake.state.core(0).fb) == (PauseReason.DATABASE, -5)
    fake.reboot()
    fake.post(Resume(1))
    assert (fake.state.lifecycle, fake.state.incidents) == (Lifecycle.RUNNING, ())
    fake.fire()
    assert fake.worker.spec.value > failing.value


KILLED = pytest.mark.parametrize("how", ["a restart of the tuner", "a crash"])


def killed_in_a_test(how: str):
    fake = running_fake()
    while fake.worker is None:
        fake.fire()
    fake.crash() if how == "a crash" else fake.new_process()
    return fake


@pytest.mark.req("L18.c.resume")
@KILLED
def test_a_resume_whose_store_fails_leaves_the_fake_world_as_it_was_and_the_next_one_resumes(how):
    fake = killed_in_a_test(how)
    before = fake.asked_from()
    fake.faults.fail_commits = 1
    assert fake.post(Resume(1)) == "session 1 is not resumed, nothing was changed: injected database failure"
    assert (fake.asked_from(), fake.faults.fail_commits) == (before, 0)
    assert (fake.post(Resume(1)), fake.state.lifecycle) == (None, Lifecycle.RUNNING)


@pytest.mark.req("L18.c.resume")
def test_a_re_engage_whose_store_fails_is_refused_in_the_fake_world_as_any_resume():
    fake = quarantined_by_three_crashes_of_one_value()
    fake.new_process()
    before = fake.asked_from()
    fake.faults.fail_commits = 1
    refused = fake.post(Resume(1, reengage=True))
    assert refused == "session 1 is not resumed, nothing was changed: injected database failure"
    assert fake.asked_from() == before


@pytest.mark.req("L18.c.resume")
def test_a_resume_that_would_quarantine_and_cannot_be_stored_is_refused_and_quarantines_once_it_can():
    fake = fresh(2, [-40, -6], 1, max_offset=-40, k_1t=2, wait_between_cores_s=0.0, starts=((0, -30),))
    start(fake)
    for crash in range(3):
        while fake.worker is None:
            assert fake.progress()
        fake.crash()
        if crash < 2:
            fake.post(Resume(1))
    before = fake.asked_from()
    fake.faults.fail_commits = 1
    assert fake.post(Resume(1)) == "session 1 is not resumed, nothing was changed: injected database failure"
    assert fake.asked_from() == before
    assert (fake.post(Resume(1)), fake.state.lifecycle) == (None, Lifecycle.QUARANTINED)


@pytest.mark.req("L18.c.resume")
def test_the_resume_of_an_abort_whose_store_fails_is_not_refused_in_the_fake_world():
    fake = killed_in_a_test("a restart of the tuner")
    fake.faults.fail_commits = 1
    assert fake.post(Resume(1, abort=True)) is None
    assert fake.state.pause.reason is PauseReason.DATABASE


@pytest.mark.req("L18.c.resume")
@KILLED
def test_a_resume_told_to_re_engage_a_session_that_is_not_quarantined_is_refused_in_the_fake_world_as_any(how):
    fake = killed_in_a_test(how)
    before = fake.asked_from()
    fake.faults.fail_commits = 1
    refused = fake.post(Resume(1, reengage=True))
    assert refused == "session 1 is not resumed, nothing was changed: injected database failure"
    assert fake.asked_from() == before


@pytest.mark.req("L18.c.resume")
def test_an_abort_whose_resume_pauses_with_the_store_down_ends_aborted_with_every_core_at_stock():
    fake = tiny(1, [-3])
    while fake.worker is None or not any(fake.co.values()):
        assert fake.progress()
    for move in ("killed", "scalar", "dbfail", "abort"):
        act(fake, move)
    assert (fake.state.lifecycle, fake.co) == (Lifecycle.ABORTED, {0: 0})


RECORDS_A_READ_TAKES = {
    "a machine check with the crash": ("crash_mce",),
    "a shared machine check with the crash": ("crash_shared",),
    "a machine check logged at rest": ("pause", "deliver", "mce_logged"),
    "a core another program held at the crash": ("outside", "deliver", "crash"),
    "a machine check on another program's value": ("outside", "deliver", "mce_theirs"),
}


@pytest.mark.req("L18.c.resume")
@pytest.mark.parametrize("record", RECORDS_A_READ_TAKES)
def test_a_refused_resume_puts_back_every_record_its_read_took_from_the_fake_world(record):
    fake = tiny(2, [-3, -2], 2)
    while fake.worker is None:
        assert fake.progress()
    for move in RECORDS_A_READ_TAKES[record]:
        act(fake, move)
    resume = user_resume(fake)
    fake.new_process()
    asked = fake.asked_from()
    fake.faults.fail_commits = 1
    assert fake.post(resume) == "session 1 is not resumed, nothing was changed: injected database failure"
    assert (fake.faults.fail_commits, fake.asked_from()) == (0, asked)


@pytest.mark.req("L18.c.resume")
def test_the_harness_catches_a_machine_that_moves_the_session_before_the_last_boot_was_read(monkeypatch):
    fake = killed_in_a_test("a restart of the tuner")

    def early(state, event, world):
        result = transition(state, event, world)
        return replace(result, state=reconstruct(fake.db)) if isinstance(event, Resume) else result

    monkeypatch.setattr(_tuner_world, "transition", early)
    with pytest.raises(Broken, match="a resume moved the session before the last boot was read"):
        fake.post(Resume(1))


BEFORE_ITS_STORE = {
    "an event row": lambda state: (Announce("resumed", "written before the store"),),
    "the Curve Shaper": lambda state: (WriteShaper(state.shaper),),
    "a CO write": lambda state: tuple(WriteCO(core, value) for core, value in state.baseline),
}


@pytest.mark.req("L18.c.resume")
@KILLED
@pytest.mark.parametrize("what", BEFORE_ITS_STORE)
def test_the_harness_catches_a_machine_whose_resume_writes_before_its_store(monkeypatch, how, what):
    fake = killed_in_a_test(how)

    def early(state, event, world):
        result = transition(state, event, world)
        if not isinstance(event, CrashEvidenceRead):
            return result
        return replace(result, effects=(*BEFORE_ITS_STORE[what](result.state), *result.effects))

    monkeypatch.setattr(_tuner_world, "transition", early)
    with pytest.raises(Broken, match="a resume ran [A-Za-z]+ before its store"):
        fake.post(Resume(1))


@pytest.mark.req("L18.c.resume")
def test_the_harness_catches_a_read_that_moves_what_a_refused_resume_leaves(monkeypatch):
    fake = killed_in_a_test("a crash")
    apply = Fake.apply

    def moving(self, state, effect):
        if isinstance(effect, ReadCrashEvidence):
            self.marked_no_failure = not self.marked_no_failure
        return apply(self, state, effect)

    monkeypatch.setattr(Fake, "apply", moving)
    fake.faults.fail_commits = 1
    with pytest.raises(Broken, match="a resume whose read or store failed had already moved marked_no_failure"):
        fake.post(Resume(1))

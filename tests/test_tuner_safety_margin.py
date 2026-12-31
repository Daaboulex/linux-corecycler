from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from corecycler.tuner.live import config_from_json, config_to_json, stored_from_json, stored_to_json
from corecycler.tuner.live_hw import rest_text
from corecycler.tuner.machine.session import config_problem, transition
from corecycler.tuner.machine.types import (
    Abort,
    ContinueOnSetup,
    Evidence,
    KernelLogRead,
    Lifecycle,
    MachineConfig,
    Mode,
    PauseReason,
    Stage,
    Start,
    StartBoth,
    ValidateProfile,
    Waiting,
)
from corecycler.tuner.orders import Method
from corecycler.tuner.wording import final_line, not_left_line
from tests._tuner_world import (
    SHAPER,
    SHAPER_ZERO,
    Fake,
    Resume,
    final_values,
    fresh,
    run_to_rest,
    start,
    table,
    table_words,
)

if TYPE_CHECKING:
    from collections.abc import Callable

SETUP = (("bios", "A"), (SHAPER, SHAPER_ZERO), ("pbo", "ppt 200.0 tdc 160.0 edc 225.0 scalar 1.0 boost 5850.0"))
MOVED_PPT = (*SETUP[:2], ("pbo", "ppt 180.0 tdc 160.0 edc 225.0 scalar 1.0 boost 5850.0"))


def tuned(margin: int, edges: tuple[int, ...] = (-9, -3)) -> Fake:
    """A session run to its end whose cores pass at exactly `edges`."""
    settings = {"max_offset": -12, "k_1t": 1, "k_2t": 1, "wait_between_cores_s": 0.0, "safety_margin": margin}
    fake = fresh(len(edges), list(edges), 2, **settings)
    fake.setup = SETUP
    start(fake)
    run_to_rest(fake, 6000)
    assert fake.state.lifecycle is Lifecycle.COMPLETED
    assert passed(fake) == dict(enumerate(edges))
    return fake


def passed(fake: Fake) -> dict[int, int]:
    return {r.core: r.value for r in fake.state.cores}


@pytest.mark.req("MARGIN.kept")
@pytest.mark.parametrize(("margin", "on_the_cores"), [(0, {0: -9, 1: -3}), (2, {0: -7, 1: -1}), (5, {0: -4, 1: 0})])
def test_a_finished_session_leaves_each_core_milder_than_the_value_that_passed_and_never_above_0(margin, on_the_cores):
    fake = tuned(margin)
    assert fake.co == on_the_cores
    assert passed(fake) == {0: -9, 1: -3}


@pytest.mark.req("MARGIN.kept")
def test_the_margin_is_five_counts_unless_it_is_set_and_never_below_none():
    cfg = MachineConfig(Mode.CO, Method.SEQUENTIAL, (0,))
    assert (cfg.safety_margin, cfg.kept(-20), cfg.kept(-5), cfg.kept(-4), cfg.kept(0)) == (5, -15, 0, 0, 0)
    assert config_problem(replace(cfg, safety_margin=0), (-50, 10)) is None
    assert config_problem(replace(cfg, safety_margin=-1), (-50, 10)) == "safety_margin -1 is below 0"


@pytest.mark.req("MARGIN.said")
def test_the_end_of_a_session_names_the_final_values_and_the_ones_that_passed():
    assert tuned(2).log[-1] == "completed: final values 0: -7, 1: -1; passed at 0: -9, 1: -3"
    assert tuned(0).log[-1] == "completed: final values 0: -9, 1: -3"
    assert final_line(((0, 0),), ((0, 0),)) == "final values 0: 0"


@pytest.mark.req("MARGIN.said")
def test_the_driver_names_both_values_of_a_completed_session_and_only_the_tested_one_of_another():
    fake = tuned(5)
    first, second = fake.state.cores
    assert rest_text(first, fake.state.config, True) == "0=-4 (proven at -9, fb -10)"
    assert rest_text(second, fake.state.config, True) == "1=0 (proven at -3, fb -4)"
    assert rest_text(first, fake.state.config, False) == "0=-9 (proven, fb -10)"
    assert rest_text(first, replace(fake.state.config, safety_margin=0), True) == "0=-9 (proven, fb -10)"


@pytest.mark.req("MARGIN.once")
def test_validating_again_and_again_tests_the_values_that_passed_and_never_adds_the_margin_up():
    fake = tuned(2)
    for _ in range(3):
        fake.post(ValidateProfile(1))
        assert fake.state.lifecycle is Lifecycle.RUNNING, fake.log[-1]
        while fake.worker is None:
            fake.fire()
        assert dict(fake.worker.spec.vector) == {0: -9, 1: -3}
        run_to_rest(fake, 6000)
        assert (fake.state.lifecycle, fake.co, passed(fake)) == (
            Lifecycle.COMPLETED,
            {0: -7, 1: -1},
            {0: -9, 1: -3},
        )


@pytest.mark.req("MARGIN.once")
def test_a_validation_that_fails_moves_the_final_value_with_the_value_that_passes_now():
    fake = tuned(2)
    fake.edges[0] = -7
    fake.post(ValidateProfile(1))
    run_to_rest(fake, 6000)
    assert (fake.state.lifecycle, passed(fake)[0], fake.co[0]) == (Lifecycle.COMPLETED, -7, -5)


@pytest.mark.req("MARGIN.once")
def test_validate_asks_nothing_over_the_final_values_and_asks_over_the_tested_ones():
    fake = tuned(2)
    final, tested = (replace(fake.world(), bios_co=((0, value), (1, -1))) for value in (-7, -9))
    assert transition(fake.state, ValidateProfile(1), final).asks == ()
    assert transition(fake.state, ValidateProfile(1), tested).asks == (not_left_line(((0, -9),)),)


@pytest.mark.req("MARGIN.once")
def test_an_aborted_validation_puts_the_final_values_back_not_the_tested_ones():
    fake = tuned(2)
    fake.post(ValidateProfile(1))
    while fake.worker is None:
        fake.fire()
    assert fake.co == {0: -9, 1: -3}
    fake.post(Abort())
    assert (fake.state.lifecycle, fake.co) == (Lifecycle.COMPLETED, {0: -7, 1: -1})


@pytest.mark.req("MARGIN.once")
def test_a_new_setup_found_at_a_validation_and_continued_adds_no_second_margin():
    fake = tuned(2)
    fake.setup = MOVED_PPT
    fake.post(ValidateProfile(1))
    assert fake.state.pause.reason is PauseReason.SETUP_CHANGED
    fake.post(ContinueOnSetup(2, acknowledged=True))
    run_to_rest(fake, 6000)
    assert (fake.state.lifecycle, passed(fake), fake.co) == (
        Lifecycle.COMPLETED,
        {0: -9, 1: -3},
        {0: -7, 1: -1},
    )


@pytest.mark.req("MARGIN.once")
def test_both_mode_splits_the_values_that_passed_and_takes_the_margin_off_its_co_at_the_end():
    fake = tuned(2)
    fake.edges_hot = fake.edges_transient = dict(fake.edges)
    fake.edges = {core: edge - 1 for core, edge in fake.edges.items()}
    fake.post(StartBoth(1, 2, 7))
    assert passed(fake) == {0: -9, 1: -3}
    run_to_rest(fake, 6000)
    assert (fake.state.lifecycle, fake.state.config.safety_margin) == (Lifecycle.COMPLETED, 2)
    assert (fake.co, fake.shaper_now()) == ({0: -7, 1: -1}, table_words(table(-1)))


@pytest.mark.req("MARGIN.once")
def test_the_next_session_starts_from_the_values_that_passed():
    fake = tuned(2)
    fake.post(Start(fake.config, 2, 7, acknowledged=True))
    assert {r.core: r.start for r in fake.state.cores} == {0: -9, 1: -3}


@pytest.mark.req("MARGIN.stored")
def test_a_session_stored_before_the_margin_existed_keeps_the_values_it_left_on_the_cores():
    raw = json.loads(json.dumps(stored_to_json(tuned(2).db)))
    assert stored_from_json(raw, continued=False).config.safety_margin == 2
    del raw["config"]["safety_margin"]
    older = stored_from_json(raw, continued=False)
    assert (older.config.safety_margin, final_values(older)) == (0, {0: -9, 1: -3})


@pytest.mark.req("MARGIN.stored")
def test_a_configuration_file_that_names_no_margin_gets_the_usual_one():
    given = config_to_json(MachineConfig(Mode.CO, Method.SEQUENTIAL, (0,), safety_margin=3))
    assert config_from_json(given).safety_margin == 3
    del given["safety_margin"]
    assert config_from_json(given).safety_margin == 5
    with pytest.raises(ValueError, match="wrong types for safety_margin"):
        config_from_json({**given, "safety_margin": 2.5})


def applied(fake: Fake) -> bool:
    flow = fake.state.flow
    return flow is not None and flow.stage is Stage.FINALIZE and flow.applied


def tuned_until(reached: Callable[[Fake], bool], margin: int) -> Fake:
    settings = {"max_offset": -12, "k_1t": 1, "k_2t": 1, "wait_between_cores_s": 0.0, "safety_margin": margin}
    fake = fresh(2, [-9, -3], 2, **settings)
    fake.setup = SETUP
    start(fake)
    while not reached(fake):
        assert fake.progress()
    return fake


def between_live1_tests(fake: Fake) -> bool:
    return fake.state.flow.stage is Stage.LIVE1 and isinstance(fake.state.slot, Waiting)


@pytest.mark.req("MARGIN.record")
@pytest.mark.parametrize(("margin", "ran_at"), [(2, -7), (0, -9)])
def test_a_machine_check_no_moment_places_once_the_final_values_are_on_is_charged_to_the_final_value(margin, ran_at):
    fake = tuned_until(applied, margin)
    assert fake.co[0] == ran_at
    slot = fake.state.slot
    assert isinstance(slot, Waiting)
    record = Evidence(0, corrected=True, charged=None)
    fake.post(KernelLogRead(slot.token, (record,)))
    assert (fake.state.core(0).fb, fake.state.core(0).value) == (ran_at, ran_at + 1)


@pytest.mark.req("MARGIN.record")
def test_a_machine_check_no_moment_places_while_the_session_still_tests_is_charged_to_the_tested_value():
    fake = tuned_until(between_live1_tests, 2)
    assert fake.state.core(0).value == -9
    fake.post(KernelLogRead(fake.state.slot.token, (Evidence(0, corrected=True, charged=None),)))
    assert (fake.state.core(0).fb, fake.state.core(0).value) == (-9, -8)


@pytest.mark.req("MARGIN.kept")
def test_a_resume_after_a_death_at_the_final_values_writes_the_final_values_again():
    fake = tuned_until(applied, 2)
    fake.new_process()
    fake.post(Resume(1))
    run_to_rest(fake, 6000)
    assert (fake.state.lifecycle, fake.co) == (Lifecycle.COMPLETED, {0: -7, 1: -1})

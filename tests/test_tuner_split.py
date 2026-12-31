from __future__ import annotations

import json
from dataclasses import asdict

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from corecycler.tuner import live
from corecycler.tuner.live import Bound, Split, UnreadableEvidenceError
from corecycler.tuner.machine.types import CoreRecord, Evidence, Phase, Stored
from tests.test_tuner_live import config, single_core_row

FAST = [[5500, 55, 20.0]]
ALL_CORE = [[4900, 80, 20.0]]


def session(values, status="completed", baseline=None):
    return Stored(
        session_id=4,
        status=status,
        config=config(),
        seed=7,
        baseline=tuple((baseline or dict.fromkeys(values, 0)).items()),
        cores=tuple(CoreRecord(core, phase=Phase.PROVEN, value=value) for core, value in values.items()),
        flow=None,
    )


def many_core_row(stage, vector, verdict, clocks, named=(), records=(), row=0, ended=True):
    return {
        "id": row,
        "stage": stage,
        "core": vector[0][0],
        "value": vector[0][1],
        "vector_json": json.dumps(vector),
        "verdict": verdict,
        "ended_at": "2026-11-28T10:00:00+00:00" if ended else None,
        "named_json": json.dumps(list(named)) if ended else None,
        "evidence_json": json.dumps({"records": [asdict(found) for found in records], "unblamed_corrected": False})
        if ended
        else None,
        "coverage_json": None
        if clocks is None
        else json.dumps({str(core): {"cells": cells, "unreadable_s": 0.0} for core, cells in clocks.items()}),
    }


def shaper(max_at_50):
    return (
        ("Min", (0, 0, 0)),
        ("Low", (0, 0, 0)),
        ("Medium", (0, 0, 0)),
        ("High", (0, 0, 0)),
        ("Max", (0, max_at_50, 0)),
    )


@pytest.mark.req("A2.split")
def test_the_core_whose_single_core_limit_lies_closest_to_its_co_sets_the_value_max_takes_at_50_c():
    found = live.split(
        [
            single_core_row("search", 0, -50, "silicon", FAST, row=1),
            single_core_row("search", 0, -48, "pass", FAST),
            single_core_row("search", 0, -46, "pass", FAST),
            single_core_row("search", 1, -32, "pass", FAST),
            single_core_row("search", 1, -29, "silicon", FAST, row=2),
            single_core_row("live1", 1, -26, "pass", FAST),
            single_core_row("search", 1, -24, "thermal", FAST),
            single_core_row("steady", 1, -22, "silicon", ALL_CORE),
            single_core_row("search", 2, -45, "pass", [[5400, 55, 20.0]]),
            single_core_row("search", 2, -44, None, None, ended=False, row=3),
            single_core_row("search", 2, -43, "pass", [[5400, 55, 20.0]]),
            single_core_row("search", 3, -36, "pass", FAST),
            single_core_row("search", 3, -35, "silicon", [], row=4),
            single_core_row("search", 3, -34, "pass", FAST),
        ],
        session({0: -44, 1: -23, 2: -39, 3: -30}),
    )
    assert found == Split(
        co=((0, -44), (1, -23), (2, -39), (3, -30)),
        limits=((0, -48), (1, -26), (2, -43), (3, -34)),
        bounds=(
            (0, Bound(-50, 1, "search")),
            (1, Bound(-29, 2, "search")),
            (2, Bound(-44, 3, "search")),
            (3, Bound(-35, 4, "search")),
        ),
        past=(),
        shaper=shaper(-3),
        binding=(1,),
        gap=3,
    )


@pytest.mark.req("A2.split")
@pytest.mark.parametrize(("clocks", "limit"), [(FAST, -28), (None, -28), ([[5500, 55, 0.0]], -28), (ALL_CORE, -33)])
def test_a_record_on_a_core_held_beside_another_core_s_test_bounds_it_unless_it_never_ran_at_its_own_clocks(
    clocks, limit
):
    beside = many_core_row(
        "live1",
        [[0, -40], [1, -30]],
        "pass",
        None if clocks is None else {0: FAST, 1: clocks},
        records=(Evidence(1, corrected=True),),
        row=9,
    )
    found = live.split(
        [
            single_core_row("search", 0, -41, "pass", FAST),
            single_core_row("search", 1, -33, "pass", FAST),
            single_core_row("search", 1, -28, "pass", FAST),
            beside,
        ],
        session({0: -38, 1: -26}),
    )
    assert dict(found.limits) == {0: -41, 1: limit}
    assert dict(found.bounds).get(1) == (Bound(-30, 9, "live1") if limit == -28 else None)


@pytest.mark.req("A2.split")
@pytest.mark.parametrize("stage", ["transient", "bisect", "soak"])
def test_a_failed_many_core_test_naming_no_core_bounds_every_core_it_held_off_baseline_at_its_own_clocks(stage):
    failed = many_core_row(stage, [[0, -35], [1, -25], [2, 0]], "silicon", {0: FAST, 1: ALL_CORE, 2: FAST}, row=5)
    found = live.split(
        [
            single_core_row("search", 0, -37, "pass", FAST),
            single_core_row("search", 0, -33, "pass", FAST),
            single_core_row("search", 1, -28, "pass", FAST),
            single_core_row("search", 2, -6, "pass", FAST),
            failed,
        ],
        session({0: -32, 1: -24, 2: -5}),
    )
    assert dict(found.limits) == {0: -33, 1: -28, 2: -6}
    assert dict(found.bounds) == {0: Bound(-35, 5, stage)}


@pytest.mark.req("A2.split")
def test_a_failed_many_core_test_naming_cores_bounds_only_those():
    named = many_core_row("transient", [[0, -35], [1, -30]], "silicon", {0: FAST, 1: FAST}, named=(1,), row=6)
    found = live.split(
        [
            single_core_row("search", 0, -37, "pass", FAST),
            single_core_row("search", 1, -32, "pass", FAST),
            single_core_row("search", 1, -29, "pass", FAST),
            named,
        ],
        session({0: -32, 1: -27}),
    )
    assert dict(found.limits) == {0: -37, 1: -29}
    assert dict(found.bounds) == {1: Bound(-30, 6, "transient")}


@pytest.mark.req("A2.split")
@pytest.mark.parametrize("verdict", ["pass", "thermal", "environment", "apparatus"])
def test_a_many_core_test_graded_no_failure_and_naming_no_core_bounds_nothing(verdict):
    found = live.split(
        [
            single_core_row("search", 0, -37, "pass", FAST),
            many_core_row("steady", [[0, -35]], verdict, {0: FAST}),
        ],
        session({0: -32}),
    )
    assert (found.limits, found.bounds) == (((0, -37),), ())


@pytest.mark.req("A2.split")
@pytest.mark.parametrize("stage", ["steady", "live1", "search"])
def test_a_test_that_never_ended_bounds_every_core_it_held_off_baseline_and_its_tested_core(stage):
    hung = many_core_row(stage, [[0, -35], [1, -2], [2, -4]], None, None, row=7, ended=False)
    found = live.split(
        [
            single_core_row("search", 0, -38, "pass", FAST),
            single_core_row("search", 0, -34, "pass", FAST),
            single_core_row("search", 1, -3, "pass", FAST),
            single_core_row("search", 1, -1, "pass", FAST),
            single_core_row("search", 2, -6, "pass", FAST),
            single_core_row("search", 2, -3, "pass", FAST),
            hung,
        ],
        session({0: -30, 1: 0, 2: -3}, baseline={0: 0, 1: -2, 2: 0}),
    )
    assert dict(found.limits) == {0: -34, 1: -3, 2: -3}
    assert dict(found.bounds) == {0: Bound(-35, 7, stage), 2: Bound(-4, 7, stage)}


@pytest.mark.req("A2.split")
def test_a_one_core_test_that_never_ended_bounds_its_tested_core_even_at_its_baseline():
    found = live.split(
        [
            single_core_row("search", 0, -3, "pass", FAST),
            single_core_row("search", 0, 0, None, None, ended=False, row=8),
        ],
        session({0: 0}),
    )
    assert isinstance(found, str)


@pytest.mark.req("A2.split")
def test_a_pass_with_no_covered_seconds_proves_nothing():
    found = live.split(
        [
            single_core_row("search", 0, -40, "pass", [[5500, 55, 0.0]]),
            single_core_row("search", 0, -36, "pass", None),
            single_core_row("search", 0, -34, "pass", FAST),
        ],
        session({0: -30}),
    )
    assert dict(found.limits) == {0: -34}


@pytest.mark.req("A2.split")
def test_a_record_on_the_tested_core_fails_its_one_core_pass():
    found = live.split(
        [
            single_core_row("search", 0, -40, "pass", FAST),
            single_core_row("search", 0, -36, "pass", FAST, records=(Evidence(0, corrected=True),), row=3),
            single_core_row("search", 0, -34, "pass", FAST),
            single_core_row("search", 1, -20, "pass", FAST),
        ],
        session({0: -30, 1: -18}),
    )
    assert dict(found.limits) == {0: -34, 1: -20}
    assert dict(found.bounds) == {0: Bound(-36, 3, "search")}


@pytest.mark.req("A2.split")
def test_a_core_whose_co_lies_past_its_limit_holds_the_shared_value_at_0_and_is_named():
    found = live.split(
        [
            single_core_row("search", 0, -29, "silicon", FAST),
            single_core_row("search", 0, -28, "pass", FAST),
            single_core_row("search", 1, -21, "pass", FAST),
        ],
        session({0: -30, 1: -20}),
    )
    assert (found.past, found.binding, found.gap, found.shaper) == ((0,), (0,), -2, shaper(0))


@pytest.mark.req("A2.split")
def test_every_core_at_the_smallest_gap_is_named_binding():
    found = live.split(
        [
            single_core_row("search", 0, -34, "pass", FAST),
            single_core_row("search", 1, -40, "pass", FAST),
            single_core_row("search", 2, -24, "pass", FAST),
        ],
        session({0: -30, 1: -35, 2: -20}),
    )
    assert (found.binding, found.gap, found.past, found.shaper) == ((0, 2), 4, (), shaper(-4))


@pytest.mark.req("A2.split")
def test_a_pass_covered_for_under_a_second_still_proves_its_value():
    found = live.split([single_core_row("search", 0, -34, "pass", [[5500, 55, 0.5]])], session({0: -30}))
    assert dict(found.limits) == {0: -34}


@pytest.mark.req("A2.split")
def test_a_failed_one_core_test_charges_its_core_and_never_the_cores_held_beside_it():
    failed = many_core_row("live1", [[0, -40], [1, -30]], "silicon", {0: FAST, 1: FAST}, row=13)
    found = live.split(
        [
            single_core_row("search", 0, -42, "pass", FAST),
            single_core_row("search", 0, -38, "pass", FAST),
            single_core_row("search", 1, -33, "pass", FAST),
            failed,
        ],
        session({0: -36, 1: -28}),
    )
    assert dict(found.limits) == {0: -38, 1: -33}
    assert dict(found.bounds) == {0: Bound(-40, 13, "live1")}


@pytest.mark.req("A2.split")
def test_a_failed_all_core_test_naming_no_core_charges_the_cores_held_off_baseline_not_its_first_core():
    failed = many_core_row("transient", [[0, 0], [1, -30]], "silicon", {0: FAST, 1: FAST}, row=14)
    found = live.split(
        [
            single_core_row("search", 0, -3, "pass", FAST),
            single_core_row("search", 1, -33, "pass", FAST),
            single_core_row("search", 1, -28, "pass", FAST),
            failed,
        ],
        session({0: -2, 1: -26}),
    )
    assert dict(found.limits) == {0: -3, 1: -28}
    assert dict(found.bounds) == {1: Bound(-30, 14, "transient")}


@pytest.mark.req("A2.split")
def test_a_record_on_a_core_the_test_did_not_hold_charges_nothing():
    beside = many_core_row("steady", [[0, -35]], "pass", {0: FAST}, named=(1,), records=(Evidence(1, corrected=True),))
    found = live.split(
        [single_core_row("search", 0, -37, "pass", FAST), single_core_row("search", 1, -20, "pass", FAST), beside],
        session({0: -32, 1: -18}),
    )
    assert (dict(found.limits), found.bounds) == ({0: -37, 1: -20}, ())


@pytest.mark.req("A2.split")
def test_a_passing_all_core_test_and_a_one_core_test_that_never_ended_prove_no_single_core_value():
    found = live.split(
        [
            single_core_row("search", 0, -30, "pass", FAST),
            many_core_row("steady", [[0, -40]], "pass", {0: FAST}),
            single_core_row("search", 1, -20, "pass", FAST),
            single_core_row("search", 1, -24, None, FAST, ended=False, row=15),
        ],
        session({0: -28, 1: -18}),
    )
    assert dict(found.limits) == {0: -30, 1: -20}
    assert dict(found.bounds) == {1: Bound(-24, 15, "search")}


@pytest.mark.req("A2.split")
def test_a_one_core_failure_at_clocks_no_pass_reached_bounds_nothing_and_proves_nothing():
    found = live.split(
        [
            single_core_row("search", 0, -25, "pass", FAST),
            single_core_row("search", 0, -20, "silicon", ALL_CORE, row=16),
        ],
        session({0: -22}),
    )
    assert (dict(found.limits), found.bounds) == ({0: -25}, ())


@pytest.mark.req("A2.split")
def test_the_bound_names_the_shallowest_failure_charged_to_the_core():
    found = live.split(
        [
            single_core_row("search", 0, -40, "silicon", FAST, row=17),
            single_core_row("search", 0, -36, "silicon", FAST, row=18),
            single_core_row("search", 0, -34, "pass", FAST),
        ],
        session({0: -30}),
    )
    assert dict(found.bounds) == {0: Bound(-36, 18, "search")}


@pytest.mark.req("A2.split")
@pytest.mark.parametrize(
    ("row", "strangers"),
    [
        (many_core_row("steady", [[0, -35], [5, 0]], "pass", {0: FAST}, row=12), "holds or tests cores [5]"),
        (single_core_row("search", 7, -35, "pass", FAST, row=12, vector=[[0, 0]]), "holds or tests cores [7]"),
    ],
    ids=["held", "tested"],
)
def test_a_test_holding_or_testing_a_core_its_session_does_not_own_is_refused_naming_it(row, strangers):
    with pytest.raises(UnreadableEvidenceError) as raised:
        live.split([single_core_row("search", 0, -37, "pass", FAST), row], session({0: -32}))
    assert str(raised.value) == f"test 12 {strangers}, which its session does not own"


NO_PASS = "has no single-core pass with covered seconds shallower than every failure charged to it"


@pytest.mark.req("A2.split")
@pytest.mark.parametrize(
    ("rows", "held", "said"),
    [
        ([single_core_row("search", 0, -40, "pass", FAST)], session({0: -30}, status="paused"), "session 4 is paused"),
        ([], session({}), "session 4 holds no core"),
        ([], session({}, status="paused"), "session 4 is paused"),
        ([single_core_row("search", 0, -40, "pass", FAST)], session({0: -30, 1: -30}), f"core 1 {NO_PASS}"),
        (
            [single_core_row("search", 0, -40, "pass", FAST), single_core_row("search", 0, -38, "silicon", FAST)],
            session({0: -30}),
            f"core 0 {NO_PASS}",
        ),
        (
            [
                single_core_row("search", 0, -40, "pass", FAST),
                single_core_row("search", 0, -38, None, None, ended=False),
            ],
            session({0: -30}),
            f"core 0 {NO_PASS}",
        ),
    ],
    ids=[
        "not completed",
        "no core",
        "not completed and no core",
        "a core with no pass",
        "a pass only below a failure",
        "only below a hang",
    ],
)
def test_a_split_is_refused_by_name_and_never_guessed(rows, held, said):
    refused = live.split(rows, held)
    assert isinstance(refused, str)
    assert refused.startswith(said)
    assert refused.endswith("not completed, so its CO is not proven all-core") == (said == "session 4 is paused")


@pytest.mark.req("A2.split")
def test_a_many_core_test_with_evidence_in_no_shape_a_build_writes_is_refused_naming_it():
    broken = many_core_row("steady", [[0, -35]], "silicon", {0: FAST}, row=11)
    broken["evidence_json"] = "[]"
    with pytest.raises(UnreadableEvidenceError, match="test 11 has evidence_json"):
        live.split([single_core_row("search", 0, -37, "pass", FAST), broken], session({0: -32}))


ONE_CORE = st.lists(st.tuples(st.integers(-12, 0), st.sampled_from(["pass", "silicon", None])), min_size=1, max_size=6)
MANY_CORE = st.lists(st.tuples(st.sampled_from(["transient", "bisect"]), st.booleans(), st.booleans()), max_size=3)


@pytest.mark.req("A2.split")
@settings(max_examples=400, deadline=None)
@given(st.dictionaries(st.integers(0, 3), st.tuples(st.integers(-5, 0), ONE_CORE), min_size=1, max_size=4), MANY_CORE)
def test_max_takes_minus_the_smallest_gap_to_a_pass_above_every_failure_charged_at_the_core_s_own_clocks(cores, many):
    rows = [
        single_core_row("search", core, value, verdict, None if verdict is None else FAST, ended=verdict is not None)
        for core, (_, tests) in cores.items()
        for value, verdict in tests
    ]
    vector = [[core, co - 1] for core, (co, _) in cores.items()]
    for stage, hung, fast in many:
        clocks = None if hung else {core: FAST if fast else ALL_CORE for core, _ in vector}
        rows.append(many_core_row(stage, vector, None if hung else "silicon", clocks, ended=not hung))
    found = live.split(rows, session({core: co for core, (co, _) in cores.items()}))

    def limit(core):
        co, tests = cores[core]
        beside = [co - 1 for _, hung, fast in many if hung or fast]
        floor = max([value for value, verdict in tests if verdict != "pass"] + beside, default=None)
        return min(
            (value for value, verdict in tests if verdict == "pass" and (floor is None or value > floor)), default=None
        )

    limits = {core: limit(core) for core in cores}
    if None in limits.values():
        assert isinstance(found, str)
        return
    shared = min(0, -min(co - limits[core] for core, (co, _) in cores.items()))
    assert dict(found.limits) == limits
    assert found.shaper == shaper(shared)
    assert found.past == tuple(core for core, co in found.co if co < limits[core])
    assert all(co + shared >= min(co, limits[core]) for core, co in found.co)

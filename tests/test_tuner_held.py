from __future__ import annotations

import itertools

import pytest

from corecycler.history.db import CoRead, JournalRow
from corecycler.tuner.held import Held, after, at_end, boot_values, may_hold, unproven

VALUES = (0, -1, -2)
TOOL, OTHER = "the tool", "another program"


def row(moment: int, value: int, confirmed: bool, session: int = 1, survived: bool = False) -> JournalRow:
    return JournalRow(moment, session, 0, value, "boot-a", moment, confirmed, survived, False, "")


def happenings():
    """What can happen to a core between two looks at it: the tool writes a value and learns that it landed, or never
    learns whether it did; another program writes one; the tool reads it."""
    for value in VALUES:
        yield "written", value, True, True
        yield "written", value, False, True
        yield "written", value, False, False
        yield "outside", value, None, None
    yield "read", None, None, None


@pytest.mark.req("L18.d.4.death")
@pytest.mark.parametrize("booted", VALUES)
def test_what_a_core_really_holds_is_always_among_what_the_records_allow_unless_nobody_read_an_outside_write(booted):
    checked = 0
    for story in itertools.product(tuple(happenings()), repeat=4):
        truth, unread = (booted, None), False
        entries = [CoRead(0, booted, 1)]
        for moment, (kind, value, confirmed, landed) in enumerate(story, 2):
            if kind == "written":
                entries.append(row(moment, value, confirmed))
                truth = (value, TOOL) if landed else truth
                unread = unread and not landed
            elif kind == "outside":
                truth, unread = (value, OTHER), True
            else:
                entries.append(CoRead(0, truth[0], moment))
                unread = False
            if unread:
                continue
            allowed = may_hold(entries)[0]
            assert truth[0] in {held.value for held in allowed}, story
            checked += 1
            if len(allowed) == 1 and allowed[0].wrote is None:
                same_number = any(e.value == truth[0] for e in entries if isinstance(e, JournalRow))
                assert truth[1] != TOOL or same_number, story
    assert checked > 50_000


@pytest.mark.req("L18.d.4.death")
def test_a_read_that_shows_a_write_never_landed_clears_it_and_the_value_before_it_stands():
    before, tried = row(1, -5, True, survived=True), row(2, -8, False)
    may = may_hold([before, tried])[0]
    assert (unproven(may, 1).value, at_end(may, 1).value) == (-8, -8)
    seen = after(may, CoRead(0, -5, 3))
    assert (unproven(seen, 1), at_end(seen, 1)) == (None, Held(-5, before))


@pytest.mark.req("L18.d.3.outside")
def test_a_core_another_program_put_at_0_over_the_tool_s_value_is_not_at_stock_whatever_it_puts_there_next():
    wrote = row(1, -5, True)
    booted, displaced = CoRead(0, 0, 1), CoRead(0, 0, 2)
    assert [held.not_ours for held in may_hold([booted])[0]] == [False]
    assert [held.not_ours for held in may_hold([wrote, displaced])[0]] == [True]
    assert [held.not_ours for held in may_hold([wrote, CoRead(0, -9, 2), CoRead(0, 0, 3)])[0]] == [True]


@pytest.mark.req("L18.d.4.death")
def test_of_several_writes_nobody_confirmed_the_mildest_unproven_one_is_blamed_and_another_session_s_never_is():
    tries = [row(1, 0, True), row(2, -8, False), row(3, -6, False), row(4, -9, False, session=2)]
    may = may_hold(tries)[0]
    assert unproven(may, 1).value == -6
    assert unproven(may, 2).value == -9
    assert unproven(may, 3) is None


@pytest.mark.req("L24.tuned_bios")
def test_a_core_booted_with_the_first_value_read_on_it_unless_the_tool_wrote_it_before():
    reads = [CoRead(0, -7, 5), CoRead(0, 0, 9), CoRead(1, -3, 5), CoRead(2, -4, 5)]
    assert boot_values(reads, {}) == {0: -7, 1: -3, 2: -4}
    assert boot_values(reads, {0: 6, 1: 4, 2: 5}) == {0: -7}
    assert boot_values([row(4, 0, True), *reads], {}) == {1: -3, 2: -4}

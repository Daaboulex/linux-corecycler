from __future__ import annotations

import pytest

from corecycler.tuner import wording

ZERO = "Min 0/0/0, Low 0/0/0, Medium 0/0/0, High 0/0/0, Max 0/0/0"
SET = "Min 0/0/0, Low -13/-11/-6, Medium -13/-9/-6, High -7/-5/-2, Max 0/0/0"


@pytest.mark.req("L01.15.words")
@pytest.mark.parametrize(
    ("cores", "said"),
    [
        ((3,), "3"),
        ((3, 4), "3, 4"),
        ((8, 9, 10, 11, 12, 13, 14, 15), "8 to 15"),
        ((0, 1, 2, 3, 8, 10), "0 to 3, 8, 10"),
        ((10, 8, 9, 1), "1, 8 to 10"),
        ((5, 6, 9, 10), "5, 6, 9, 10"),
    ],
)
def test_a_core_list_joins_three_or_more_neighbours_into_a_span(cores, said):
    assert wording.core_span(cores) == said


@pytest.mark.req("L01.15.words")
@pytest.mark.parametrize(
    ("values", "said"), [((-20,), "-20"), ((-20, -20), "-20"), ((-6, -50, -18), "-6 to -50"), ((5, -3), "5 to -3")]
)
def test_a_value_span_runs_from_the_value_nearest_above_to_the_deepest(values, said):
    assert wording.value_span(values) == said


@pytest.mark.req("L01.15.words")
@pytest.mark.parametrize(
    ("tuned", "selected", "said"),
    [(1, 1, "the tuned core"), (16, 16, "the 16 tuned cores"), (3, 16, "3 of the 16 tuned cores")],
)
def test_the_tuned_cores_are_counted_against_the_selection(tuned, selected, said):
    assert wording.tuned_cores(tuned, selected) == said


@pytest.mark.req("L01.15.held")
@pytest.mark.parametrize(
    ("held", "said"),
    [
        (((12, -31),), "Core 12 is not tuned and keeps its CO (-31)."),
        (
            tuple((core, -core * 3 - 6) for core in range(8, 16)),
            "Cores 8 to 15 are not tuned and keep their CO (-30 to -51).",
        ),
    ],
)
def test_untuned_cores_holding_a_co_are_named_in_one_line(held, said):
    assert wording.held_line(held) == said


@pytest.mark.req("L01.15.words")
@pytest.mark.parametrize(
    ("moves", "said"),
    [
        (((12, -25, -31),), "core 12 -25 to -31"),
        (((0, -18, 0), (1, None, -38)), "core 0 -18 to 0, core 1 unread to -38"),
        (((0, 0, -1), (1, 0, -1), (2, 0, -1)), "core 0 0 to -1, core 1 0 to -1, core 2 0 to -1"),
        (tuple((core, 0, -1) for core in range(5)), "5 cores"),
    ],
)
def test_co_moves_name_up_to_three_cores_with_their_values_and_count_the_rest(moves, said):
    assert wording.co_moves(moves) == said


@pytest.mark.req("L01.15.setup")
@pytest.mark.parametrize(
    ("was", "now", "said"),
    [
        (
            (("bios", "American Megatrends Inc. 2402 07/01/2026 5.32"),),
            (("bios", "American Megatrends Inc. 2503 09/18/2026 5.35"),),
            ["BIOS 2402 to 2503"],
        ),
        ((("bios", "F12 2026"),), (("bios", "F12 2026 beta"),), ["BIOS F12 2026 to F12 2026 beta"]),
        (
            (("kernel", "7.3.4-cachyos build a1"),),
            (("kernel", "7.3.5-cachyos build b2"),),
            ["kernel 7.3.4-cachyos to 7.3.5-cachyos"],
        ),
        ((("kernel", "7.3.5 build a1"),), (("kernel", "7.3.5 build b2"),), ["kernel rebuilt"]),
        (
            (("curve_shaper", ZERO), ("pbo", "ppt 200.0")),
            (("curve_shaper", SET), ("pbo", "ppt 230.0")),
            ["Curve Shaper", "PBO"],
        ),
        (
            (
                ("app", "1"),
                ("microcode", "a"),
                ("ryzen_smu", "a"),
                ("smu_firmware", "a"),
                ("topology", "a"),
                ("vcache", "a"),
            ),
            (
                ("app", "2"),
                ("microcode", "b"),
                ("ryzen_smu", "b"),
                ("smu_firmware", "b"),
                ("topology", "b"),
                ("vcache", "b"),
            ),
            ["tuner version", "microcode", "ryzen_smu", "SMU firmware", "core layout", "V-Cache mode"],
        ),
        ((("ccd map", "known"),), (("ccd map", "unknown"),), ["ccd map"]),
        ((("bios", "A"),), (("bios", "A"), ("kernel", "K1")), ["kernel absent to K1"]),
        ((("bios", "A"),), (("bios", "A"),), []),
    ],
)
def test_a_changed_fact_is_named_with_a_few_words_of_value_where_they_fit(was, now, said):
    assert wording.fact_moves(was, now) == said


@pytest.mark.req("KC.2", "VERDICT.46")
@pytest.mark.parametrize(
    ("outside", "said"),
    [
        (
            ((3, -20, -12),),
            "Another program wrote core 3 (-12, was -20); the tuner writes its own value again.",
        ),
        (
            ((3, -20, -12), (5, -8, 0)),
            "Another program wrote core 3 (-12, was -20), core 5 (0, was -8); the tuner writes its own values again.",
        ),
    ],
)
def test_the_cores_another_program_wrote_are_named_with_both_values(outside, said):
    assert wording.theirs_line(outside) == said


@pytest.mark.req("L24.l24a.unread")
@pytest.mark.parametrize(
    ("name", "was", "now", "said"),
    [
        ("pbo", "ppt 200.0 tdc unreadable edc 225.0", "ppt 200.0 tdc 160.0 edc 225.0", "PBO (unreadable until now)"),
        ("pbo", "ppt unreadable tdc unreadable", "ppt 200.0 tdc unreadable", "PBO (unreadable until now)"),
        ("pbo", "ppt 200.0 tdc unreadable edc 225.0", "ppt 230.0 tdc 160.0 edc 225.0", "PBO"),
        ("pbo", "ppt 200.0 tdc unreadable edc 225.0", "ppt 200.0 tdc 160.0 edc 230.0", "PBO"),
        ("pbo", "ppt 200.0 tdc unreadable", "ppt unreadable tdc 160.0", "PBO"),
        ("pbo", "tdc unreadable scalar 1", "tdc 160.0 scalar 10", "PBO"),
        (
            "stress_tools",
            "mprime 30.19; stress-ng unreadable: not installed; y-cruncher 0.8",
            "mprime 30.19; stress-ng 0.22 1a2b; y-cruncher 0.8",
            "stress programs (unreadable until now)",
        ),
        (
            "stress_tools",
            "mprime 30.19; stress-ng unreadable: not installed; y-cruncher 0.8",
            "mprime 30.19; stress-ng 0.22 1a2b; y-cruncher 0.9",
            "stress programs",
        ),
        ("stress_tools", "mprime unreadable: not installed", "mprime unreadable: timed out", "stress programs"),
        ("kernel", "7.3.4 build unreadable: Permission denied", "7.3.5 build b2", "kernel 7.3.4 to 7.3.5"),
        ("bios", "unreadable: Permission denied", "1401", "BIOS (unreadable until now)"),
    ],
)
def test_a_fact_is_unreadable_until_now_only_when_all_that_was_read_before_reads_the_same(name, was, now, said):
    assert wording.fact_moves(((name, was),), ((name, now),)) == [said]


@pytest.mark.req("L01.15.setup")
@pytest.mark.parametrize(
    ("was", "now", "said"),
    [
        (
            (("platform profile", "performance"),),
            (("platform profile", "power-saver"),),
            ["power profile performance to power-saver"],
        ),
        ((("scaling maximum MHz", "5750"),), (("scaling maximum MHz", "4300"),), ["max clock 5750 to 4300 MHz"]),
        (
            (("boost", "1"), ("governor", "a"), ("EPP", "x")),
            (("boost", "0"), ("governor", "b"), ("EPP", "y")),
            ["EPP x to y", "boost on to off", "governor a to b"],
        ),
        ((("power profile", "a"),), (), ["power profile a to absent"]),
        ((("EPP", "0"),), (("EPP", "1"),), ["EPP 0 to 1"]),
    ],
)
def test_a_changed_power_setting_is_named_with_its_values(was, now, said):
    assert wording.power_moves(was, now) == said


@pytest.mark.req("L01.15.shaper")
@pytest.mark.parametrize(
    ("fact", "said"),
    [
        (SET, "Low -13/-11/-6, Medium -13/-9/-6, High -7/-5/-2"),
        (ZERO, ""),
        (wording.NO_SHAPER, ""),
        (None, ""),
        ("unreadable: the SMU refused the read", "unreadable: the SMU refused the read"),
    ],
)
def test_the_shaper_bands_off_zero_are_read_back_from_the_recorded_fact(fact, said):
    assert wording.shaper_off_zero(fact) == said


@pytest.mark.req("L01.15.shaper", "S1.load.shaper")
def test_the_shaper_fact_is_written_band_by_band_in_the_form_it_is_read_back():
    names = ("Min", "Low", "Medium", "High", "Max")
    bands = ((0, 0, 0), (-13, -11, -6), (-13, -9, -6), (-7, -5, -2), (0, 0, 0))
    assert wording.shaper_words(names, bands) == SET
    assert wording.shaper_table(SET) == bands
    assert [wording.shaper_table(fact) for fact in (None, wording.NO_SHAPER, "unreadable: refused")] == [()] * 3
    with pytest.raises(ValueError):
        wording.shaper_words(names, bands[:4])


LIMITS_UNKNOWN = "ppt unreadable tdc unreadable edc unreadable"


@pytest.mark.req("G12.live")
@pytest.mark.parametrize(
    ("was", "now", "unread"),
    [
        (f"{LIMITS_UNKNOWN} scalar 1.0 boost 200.0", f"{LIMITS_UNKNOWN} scalar unreadable boost 200.0", ["PBO"]),
        (f"{LIMITS_UNKNOWN} scalar 1.0 boost 200.0", f"{LIMITS_UNKNOWN} scalar 2.0 boost 200.0", []),
        (f"{LIMITS_UNKNOWN} scalar unreadable boost 200.0", f"{LIMITS_UNKNOWN} scalar 1.0 boost 200.0", []),
        ("ppt 200.0 scalar 1.0", "ppt unreadable scalar 1.0", ["PBO"]),
    ],
    ids=["one part more fails", "a part moved", "a part reads again", "the first part fails"],
)
def test_a_fact_of_several_parts_is_unread_once_a_part_that_read_before_does_not(was, now, unread):
    assert wording.unread_facts((("pbo", was),), (("pbo", now),)) == unread


@pytest.mark.req("L24.tuned_bios")
@pytest.mark.parametrize(
    ("cores", "rewritten", "said"),
    [
        (
            (3,),
            True,
            "The first CO read on tuned core 3 in this boot is not the recorded one; the tuner wrote its values again.",
        ),
        (
            (3, 4),
            True,
            "The first CO read on tuned cores 3, 4 in this boot is not the recorded one; "
            "the tuner wrote its values again.",
        ),
        ((3,), False, "The first CO read on tuned core 3 in this boot is not the recorded one."),
        ((3, 4), False, "The first CO read on tuned cores 3, 4 in this boot is not the recorded one."),
    ],
)
def test_a_tuned_core_whose_bios_co_moved_across_a_reboot_is_named_once(cores, rewritten, said):
    assert wording.tuned_moved_line(cores, rewritten) == said

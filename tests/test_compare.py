"""compare: memory profiles compared from record files alone, and the command that reads them."""

from __future__ import annotations

import json
import math
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from corecycler import cli, compare

CONTEXT = {
    "bios": "1.20",
    "cpu_tuning": "CO as proven, Shaper 0",
    "power": "balanced",
    "workload": "bench 1.0, set a1b2",
}
SETTINGS = {"A": {"speed_mt": 5600, "tCL": 36}, "B": {"speed_mt": 6000, "tCL": 30}}
PLAN = {
    "schema": 1,
    "record": "plan",
    "baseline": "A",
    "candidate": "B",
    "primary": {"metric": "tokens_per_s", "higher_is_better": True, "useful_gain_percent": 2.0},
    "guardrails": [{"metric": "latency_ms", "higher_is_better": False, "tolerated_loss_percent": 1.0}],
    "minimum_blocks": 3,
}
INVENTORY = {
    "schema": 1,
    "record": "inventory",
    "board": "Board X",
    "bios": "1.20",
    "cpu": "CPU Y",
    "modules": [
        {"slot": slot, "part": "PART-1", "size_gb": 32, "ranks": 2, "base_speed_mt": 5600, "configured_speed_mt": 6000}
        for slot in ("DIMM_A1", "DIMM_A2", "DIMM_B1", "DIMM_B2")
    ],
    "clocks_mhz": {"FCLK": 2000, "UCLK": 3000, "MCLK": 3000},
    "cpu_memory_spec": {"speed_mt": 5600, "applies_to": "2 modules per channel", "source": "maker's product page"},
}
KEPT = "A is kept. No change applied."
SCOPE = "Scope: bios 1.20, cpu_tuning CO as proven, Shaper 0, power balanced, workload bench 1.0, set a1b2"
NEVER_SAID = ("safe", "fastest", "stable", "retry", "apply ", "recommend", "faulty", "defective", "should")


def run(profile: str, block: int, boot: str | None, value: float = 100.0, **changes) -> dict:
    return {
        "schema": 1,
        "record": "run",
        "origin": "measured",
        "context": dict(CONTEXT),
        "profile": profile,
        "requested": dict(SETTINGS[profile]),
        "observed": dict(SETTINGS[profile]),
        "spd_checksums": {"DIMM_A1": "ok", "DIMM_B1": "ok"},
        "boot": boot,
        "phase": "confirmation",
        "block": block,
        "completed": True,
        "error_sources": {"kernel log": True, "EDAC": True},
        "errors": [],
        "metrics": {"tokens_per_s": [value], "latency_ms": [100.0]},
        **changes,
    }


def blocks(*gains: float, **candidate) -> list[dict]:
    """One baseline boot and one candidate boot per gain, the candidate that many percent above 100."""
    found = []
    for block, gain in enumerate(gains, 1):
        found += [run("A", block, f"a{block}"), run("B", block, f"b{block}", 100.0 + gain, **candidate)]
    return found


def shown(*records: dict, unread: tuple[str, ...] = ()) -> list[str]:
    lines = compare.report([compare.parse(json.dumps(record)) for record in records], list(unread))
    assert lines[-1].startswith("Result: ")
    assert lines[-1].endswith(" No change applied.")
    assert not [word for word in NEVER_SAID for line in lines if word in line.lower()]
    return lines


def result(*records: dict) -> str:
    return shown(*records)[-1].removeprefix("Result: ")


class TestTheSixCasesOfThePlan:
    @pytest.mark.req("M2.compare.inventory")
    def test_four_modules_and_clocks_show_the_inventory_and_the_specification_warning_and_rank_nothing(self):
        assert shown(INVENTORY) == [
            "Inventory: Board X, BIOS 1.20, CPU Y",
            "  DIMM_A1: PART-1, 32 GB, ranks 2, base 5600 MT/s, configured 6000 MT/s",
            "  DIMM_A2: PART-1, 32 GB, ranks 2, base 5600 MT/s, configured 6000 MT/s",
            "  DIMM_B1: PART-1, 32 GB, ranks 2, base 5600 MT/s, configured 6000 MT/s",
            "  DIMM_B2: PART-1, 32 GB, ranks 2, base 5600 MT/s, configured 6000 MT/s",
            "  Clocks: FCLK 2000 MHz, UCLK 3000 MHz, MCLK 3000 MHz",
            "  Above the CPU specification: configured 6000 MT/s, specified up to 5600 MT/s for 2 modules per channel"
            " (maker's product page)",
            "Result: no ranked result: no runs given. No change applied.",
        ]

    @pytest.mark.req("M2.compare.credit")
    def test_a_faster_synthetic_profile_with_one_mismatched_checksum_is_blocked_and_its_evidence_kept(self):
        fake = {"origin": "synthetic", "spd_checksums": {"DIMM_A1": "ok", "DIMM_B1": "mismatch"}}
        why = (
            "synthetic, nothing was measured; SPD checksum mismatch at DIMM_B1, the read and the module not told apart"
        )
        assert shown(PLAN, *blocks(30.0, 30.0, 30.0, **fake)) == [
            f"Run B block 1 (confirmation): no credit: {why}",
            f"Run B block 2 (confirmation): no credit: {why}",
            f"Run B block 3 (confirmation): no credit: {why}",
            f"Result: no credit for B: B block 1 (confirmation): {why}. {KEPT}",
        ]

    @pytest.mark.req("M2.compare.credit")
    def test_a_profile_the_firmware_did_not_train_earns_no_credit_whatever_it_measured(self):
        trained = "firmware trained other settings than requested (speed_mt 5600, requested 6000; tCL 36, requested 30)"
        runs = blocks(30.0, 30.0, 30.0)
        runs[3]["observed"] = dict(SETTINGS["A"])
        assert shown(PLAN, *runs) == [
            f"Run B block 2 (confirmation): no credit: {trained}",
            f"Result: no credit for B: B block 2 (confirmation): {trained}. {KEPT}",
        ]

    @pytest.mark.req("M2.compare.credit")
    def test_a_boot_that_never_returned_stays_unresolved_and_counts_against_its_profile(self):
        lost = run("B", 4, None, observed=None, completed=False, error_sources={}, metrics={})
        assert shown(PLAN, *blocks(30.0, 30.0, 30.0), lost) == [
            "Run B block 4 (confirmation): no credit: no boot returned, unresolved",
            f"Result: no credit for B: B block 4 (confirmation): no boot returned, unresolved. {KEPT}",
        ]

    @pytest.mark.req("M2.compare.context")
    @pytest.mark.parametrize(
        ("key", "now", "said"),
        [
            ("bios", "1.30", "bios differs: 1.20 and 1.30"),
            ("cpu_tuning", "CO -5 deeper", "cpu_tuning differs: CO as proven, Shaper 0 and CO -5 deeper"),
        ],
    )
    def test_the_same_settings_under_a_new_bios_or_a_new_co_are_not_one_comparison(self, key, now, said):
        runs = blocks(30.0, 30.0, 30.0)
        runs[5]["context"][key] = now
        assert result(PLAN, *runs) == f"incomplete: A and B were not measured in one context ({said}). {KEPT}"

    @pytest.mark.req("M2.compare.credit")
    def test_a_run_whose_error_stream_was_not_read_earns_no_credit_and_in_the_baseline_leaves_it_incomplete(self):
        runs = blocks(30.0, 30.0, 30.0)
        runs[3]["error_sources"]["EDAC"] = False
        assert result(PLAN, *runs) == f"no credit for B: B block 2 (confirmation): error source not read: EDAC. {KEPT}"
        runs = blocks(30.0, 30.0, 30.0)
        runs[2]["error_sources"]["kernel log"] = False
        assert result(PLAN, *runs) == (
            f"incomplete: the baseline: A block 2 (confirmation): error source not read: kernel log. {KEPT}"
        )

    @pytest.mark.req("M2.compare.gain")
    def test_a_hundred_samples_on_one_boot_are_one_block(self):
        once = [
            run("A", 1, "a1", metrics={"tokens_per_s": [100.0] * 100, "latency_ms": [100.0] * 100}),
            run("B", 1, "b1", metrics={"tokens_per_s": [130.0] * 100, "latency_ms": [100.0] * 100}),
        ]
        assert result(PLAN, *once) == (
            f"insufficient independent evidence: 1 of 3 confirmation blocks hold a boot of A and a boot of B. {KEPT}"
        )

    @pytest.mark.req("M2.compare.gain")
    def test_a_gain_inside_the_measured_noise_is_a_tie(self):
        assert shown(PLAN, *blocks(3.0, -2.0, 1.0))[-2:] == [
            "Guardrail latency_ms: loss +0.0 %, at most +0.0 % at 95 % one-sided, tolerated 1.0 %",
            f"Result: tie: the gain is inside the measured noise. {KEPT}",
        ]

    @pytest.mark.req("M2.compare.gain")
    def test_an_eligible_pair_with_a_held_out_gain_and_no_regression_shows_the_advantage_its_scope_and_its_doubt(self):
        assert shown(PLAN, *blocks(5.0, 6.0, 7.0)) == [
            SCOPE,
            "B against A on tokens_per_s, 3 paired confirmation blocks: gain +6.0 %, at least +4.3 % at 95 % one-sided,"
            " asked for more than 2.0 %",
            "Guardrail latency_ms: loss +0.0 %, at most +0.0 % at 95 % one-sided, tolerated 1.0 %",
            "Result: B measured better than A: best observed among the eligible profiles for this workload,"
            " in this scope only. No change applied.",
        ]


class TestCredit:
    @pytest.mark.req("M2.compare.credit")
    @pytest.mark.parametrize(
        ("changes", "why"),
        [
            ({"observed": None}, "active settings not observed"),
            (
                {"observed": {"speed_mt": 6000}},
                "firmware trained other settings than requested (tCL not observed, requested 30)",
            ),
            ({"completed": False}, "the run did not complete"),
            ({"error_sources": {}}, "no error source given"),
            ({"errors": ["EDAC mc0 counted 1 corrected"]}, "error reported: EDAC mc0 counted 1 corrected"),
            ({"spd_checksums": {}}, "no SPD checksum given"),
            ({"spd_checksums": {"DIMM_A1": "not checked"}}, "SPD checksum not checked at DIMM_A1"),
            (
                {"completed": False, "errors": ["x", "y"], "error_sources": {"EDAC": False, "kernel log": True}},
                "the run did not complete; error source not read: EDAC; error reported: x; error reported: y",
            ),
        ],
    )
    def test_each_thing_that_takes_a_runs_credit_away_is_named(self, changes, why):
        runs = blocks(30.0, 30.0, 30.0)
        runs[1].update(changes)
        assert shown(PLAN, *runs) == [
            f"Run B block 1 (confirmation): no credit: {why}",
            f"Result: no credit for B: B block 1 (confirmation): {why}. {KEPT}",
        ]

    def test_settings_the_firmware_trained_beyond_those_requested_take_no_credit_away(self):
        runs = blocks(5.0, 6.0, 7.0)
        for found in runs:
            found["observed"]["tRFC"] = 312
        assert result(PLAN, *runs).startswith("B measured better than A")

    @pytest.mark.req("M2.compare.credit")
    def test_a_failed_discovery_run_of_the_candidate_takes_its_credit_as_a_confirmation_run_does(self):
        early = run("B", 9, "b9", phase="discovery", errors=["machine check: bank 18"])
        assert result(PLAN, *blocks(5.0, 6.0, 7.0), early) == (
            f"no credit for B: B block 9 (discovery): error reported: machine check: bank 18. {KEPT}"
        )

    def test_a_run_of_a_profile_the_plan_does_not_name_is_shown_and_decides_nothing(self):
        other = {**run("A", 1, "c1", errors=["wrong result"]), "profile": "C"}
        lines = shown(PLAN, *blocks(5.0, 6.0, 7.0), other)
        assert lines[0] == "Run C block 1 (confirmation): no credit: error reported: wrong result"
        assert lines[-1].startswith("Result: B measured better than A")

    def test_the_candidate_is_judged_before_the_baseline(self):
        runs = blocks(30.0, 30.0, 30.0)
        runs[0]["completed"] = False
        runs[5]["completed"] = False
        assert result(PLAN, *runs) == f"no credit for B: B block 3 (confirmation): the run did not complete. {KEPT}"


class TestContradictions:
    @pytest.mark.req("M2.compare.contradiction")
    def test_one_boot_named_by_two_runs_leaves_the_comparison_incomplete(self):
        runs = blocks(5.0, 6.0, 7.0)
        runs[4]["boot"] = "b1"
        assert result(PLAN, *runs) == (
            f"incomplete: boot b1 is named by B block 1 (confirmation) and A block 3 (confirmation). {KEPT}"
        )

    @pytest.mark.req("M2.compare.contradiction")
    def test_one_run_given_twice_leaves_the_comparison_incomplete(self):
        runs = blocks(5.0, 6.0, 7.0)
        again = run("B", 2, "b22", 140.0)
        assert result(PLAN, *runs, again) == f"incomplete: B block 2 (confirmation) is given twice. {KEPT}"
        early = run("B", 2, "b22", phase="discovery")
        assert result(PLAN, *runs, early).startswith("B measured better than A")

    def test_two_boots_that_never_returned_do_not_name_one_boot(self):
        lost = [run("A", block, None) for block in (7, 8)]
        assert compare.contradiction(lost) == ""

    @pytest.mark.req("M2.compare.contradiction")
    @pytest.mark.parametrize(
        ("plans", "said"), [((), "0 plans given, one is needed"), ((PLAN, PLAN), "2 plans given, one is needed")]
    )
    def test_runs_without_exactly_one_plan_are_not_ranked(self, plans, said):
        assert shown(*plans, *blocks(5.0, 6.0, 7.0)) == [f"Result: no ranked result: {said}. No change applied."]

    @pytest.mark.req("M2.compare.contradiction")
    @pytest.mark.parametrize(
        ("name", "changed", "gap"),
        [
            ("B", {"speed_mt": 6000, "tCL": 28}, "tCL differs: 30 and 28"),
            ("A", {"speed_mt": 5600}, "tCL differs: 36 and not given"),
        ],
    )
    def test_one_name_over_two_settings_is_no_profile(self, name, changed, gap):
        runs = blocks(5.0, 6.0, 7.0)
        [moved] = [found for found in runs if (found["profile"], found["block"]) == (name, 3)]
        moved["requested"], moved["observed"] = changed, changed
        assert result(PLAN, *runs) == (
            f"incomplete: {name} block 1 (confirmation) and {name} block 3 (confirmation) did not request the same"
            f" settings ({gap}). {KEPT}"
        )

    @pytest.mark.req("M2.compare.contradiction")
    @pytest.mark.parametrize("number", [int, float])
    def test_two_names_over_one_setting_are_no_comparison(self, number):
        runs = blocks(5.0, 6.0, 7.0)
        for found in runs:
            wanted = {name: number(value) for name, value in SETTINGS["B"].items()}
            found["requested"] = found["observed"] = wanted if found["profile"] == "A" else dict(SETTINGS["B"])
        assert result(PLAN, *runs) == f"incomplete: A and B requested the same settings. {KEPT}"

    @pytest.mark.req("M2.compare.contradiction")
    def test_a_file_that_was_not_read_leaves_everything_incomplete_and_is_named_first(self):
        assert shown(PLAN, *blocks(5.0, 6.0, 7.0), unread=("b.json: not JSON", "c.json: not a file")) == [
            "Not read: b.json: not JSON",
            "Not read: c.json: not a file",
            "Result: incomplete: a file was not read. No change applied.",
        ]

    def test_runs_of_only_one_of_the_two_profiles_are_incomplete(self):
        only = [found for found in blocks(5.0, 6.0, 7.0) if found["profile"] == "B"]
        assert result(PLAN, *only) == f"incomplete: runs of both A and B are needed. {KEPT}"
        only = [found for found in blocks(5.0, 6.0, 7.0) if found["profile"] == "A"]
        assert result(PLAN, *only) == f"incomplete: runs of both A and B are needed. {KEPT}"

    def test_a_fact_of_the_context_one_run_lacks_is_a_difference(self):
        runs = blocks(5.0, 6.0, 7.0)
        del runs[1]["context"]["power"]
        assert result(PLAN, *runs) == (
            f"incomplete: A and B were not measured in one context (power differs: balanced and not given). {KEPT}"
        )
        runs = blocks(5.0, 6.0, 7.0)
        runs[1]["context"]["ambient"] = "24 C"
        assert "(ambient differs: not given and 24 C)" in result(PLAN, *runs)


class TestGain:
    @pytest.mark.req("M2.compare.gain")
    def test_only_confirmation_blocks_that_hold_both_profiles_count(self):
        runs = blocks(5.0, 6.0, 7.0)
        for found in runs[:4]:
            found["phase"] = "discovery"
        assert result(PLAN, *runs).startswith("insufficient independent evidence: 1 of 3 ")
        runs = blocks(5.0, 6.0, 7.0)
        del runs[4]
        assert result(PLAN, *runs).startswith("insufficient independent evidence: 2 of 3 ")
        del runs[1]
        assert result(PLAN, *runs).startswith("insufficient independent evidence: 1 of 3 ")

    @pytest.mark.req("M2.compare.gain")
    def test_the_gain_must_lie_above_what_the_plan_asks_at_the_low_end_of_its_interval(self):
        level = blocks(2.0, 2.0, 2.0)
        assert result(PLAN, *level) == f"gain not shown to be more than asked. {KEPT}"
        eased = {**PLAN, "primary": {**PLAN["primary"], "useful_gain_percent": 1.9}}
        assert result(eased, *level).startswith("B measured better than A")
        assert result(PLAN, *blocks(1.0, 1.1, 0.9)) == f"gain not shown to be more than asked. {KEPT}"
        assert result(PLAN, *blocks(4.0, 9.0, 14.0)) == f"gain not shown to be more than asked. {KEPT}"
        assert result(PLAN, *blocks(-5.0, -6.0, -7.0)) == f"B measured worse than A. {KEPT}"
        assert result(PLAN, *blocks(0.0, 0.0, 0.0)) == f"tie: the gain is inside the measured noise. {KEPT}"

    @pytest.mark.req("M2.compare.gain")
    def test_a_gain_wholly_above_nothing_and_below_one_percent_is_not_called_worse_or_a_tie(self):
        assert result(PLAN, *blocks(0.4, 0.5, 0.6)) == f"gain not shown to be more than asked. {KEPT}"

    @pytest.mark.req("M2.compare.gain")
    def test_a_baseline_between_nothing_and_one_is_measured_against_like_any_other(self):
        runs = []
        for block in (1, 2, 3):
            runs += [run("A", block, f"a{block}", 0.5), run("B", block, f"b{block}", 0.55)]
        assert result(PLAN, *runs).startswith("B measured better than A")

    @pytest.mark.req("M2.compare.context")
    def test_the_scope_is_named_in_the_order_of_the_first_run_given(self):
        turned = dict(reversed(CONTEXT.items()))
        assert shown(PLAN, *blocks(5.0, 6.0, 7.0, context=turned))[0] == SCOPE

    @pytest.mark.req("M2.compare.gain")
    def test_a_run_counts_by_the_mean_of_its_samples_and_a_block_by_its_own_baseline(self):
        runs = [
            run("A", 1, "a1", metrics={"tokens_per_s": [90.0, 110.0], "latency_ms": [100.0]}),
            run("B", 1, "b1", metrics={"tokens_per_s": [100.0, 112.0], "latency_ms": [100.0]}),
            run("A", 2, "a2", metrics={"tokens_per_s": [50.0], "latency_ms": [100.0]}),
            run("B", 2, "b2", metrics={"tokens_per_s": [53.0], "latency_ms": [100.0]}),
        ]
        two = {**PLAN, "minimum_blocks": 2, "primary": {**PLAN["primary"], "useful_gain_percent": 0.0}}
        assert shown(two, *runs)[1] == (
            "B against A on tokens_per_s, 2 paired confirmation blocks: gain +6.0 %, at least +6.0 % at 95 % one-sided,"
            " asked for more than 0.0 %"
        )

    @pytest.mark.req("M2.compare.gain")
    def test_a_metric_where_lower_is_better_gains_by_falling(self):
        lower = {**PLAN, "primary": {"metric": "latency_ms", "higher_is_better": False, "useful_gain_percent": 2.0}}
        lower["guardrails"] = []
        runs = blocks(0.0, 0.0, 0.0)
        for found in runs[1::2]:
            found["metrics"]["latency_ms"] = [95.0]
        assert shown(lower, *runs)[1:] == [
            "B against A on latency_ms, 3 paired confirmation blocks: gain +5.0 %, at least +5.0 % at 95 % one-sided,"
            " asked for more than 2.0 %",
            "Result: B measured better than A: best observed among the eligible profiles for this workload,"
            " in this scope only. No change applied.",
        ]

    @pytest.mark.req("M2.compare.gain")
    def test_a_guardrail_that_lost_more_than_tolerated_takes_the_credit_and_one_at_the_limit_does_not(self):
        runs = blocks(5.0, 6.0, 7.0)
        for found in runs[1::2]:
            found["metrics"]["latency_ms"] = [101.0]
        assert result(PLAN, *runs).startswith("B measured better than A")
        tight = {**PLAN, "guardrails": [{**PLAN["guardrails"][0], "tolerated_loss_percent": 0.9}]}
        assert shown(tight, *runs)[-2:] == [
            "Guardrail latency_ms: loss +1.0 %, at most +1.0 % at 95 % one-sided, tolerated 0.9 %",
            f"Result: no credit for B: guardrail regression on latency_ms. {KEPT}",
        ]

    @pytest.mark.req("M2.compare.gain")
    def test_a_guardrail_whose_loss_is_only_possible_within_its_noise_still_takes_the_credit(self):
        runs = blocks(5.0, 6.0, 7.0)
        for found, latency in zip(runs[1::2], (97.0, 100.0, 103.0), strict=True):
            found["metrics"]["latency_ms"] = [latency]
        assert shown(PLAN, *runs)[-2:] == [
            "Guardrail latency_ms: loss +0.0 %, at most +5.1 % at 95 % one-sided, tolerated 1.0 %",
            f"Result: no credit for B: guardrail regression on latency_ms. {KEPT}",
        ]

    def test_a_metric_one_run_lacks_or_a_baseline_not_above_zero_is_incomplete_and_named(self):
        runs = blocks(5.0, 6.0, 7.0)
        del runs[3]["metrics"]["tokens_per_s"]
        assert result(PLAN, *runs) == f"incomplete: tokens_per_s is missing in B block 2 (confirmation). {KEPT}"
        runs = blocks(5.0, 6.0, 7.0)
        del runs[2]["metrics"]["latency_ms"]
        assert result(PLAN, *runs) == f"incomplete: latency_ms is missing in A block 2 (confirmation). {KEPT}"
        runs = blocks(5.0, 6.0, 7.0)
        runs[4]["metrics"]["tokens_per_s"] = [0.0]
        assert result(PLAN, *runs) == f"incomplete: tokens_per_s of A block 3 (confirmation) is not above 0. {KEPT}"

    def test_the_interval_is_the_mean_with_the_one_sided_margin_of_students_t_over_blocks(self):
        found = compare.interval([5.0, 6.0, 7.0])
        assert (found.blocks, found.mean) == (3, 6.0)
        assert found.margin == pytest.approx(2.920 / math.sqrt(3))
        assert (found.low, found.high) == (found.mean - found.margin, found.mean + found.margin)
        assert compare.interval([1.0, 3.0]).margin == pytest.approx(6.314 * math.sqrt(2) / math.sqrt(2))

    @pytest.mark.parametrize(("blocks_held", "factor"), [(30, 1.699), (31, 1.697), (32, 1.697), (200, 1.697)])
    def test_beyond_thirty_blocks_the_factor_of_thirty_is_kept(self, blocks_held, factor):
        gains = ([0.0, 2.0] * blocks_held)[:blocks_held]
        mean = sum(gains) / blocks_held
        spread = math.sqrt(sum((gain - mean) ** 2 for gain in gains) / (blocks_held - 1))
        assert compare.interval(gains).margin == pytest.approx(factor * spread / math.sqrt(len(gains)), rel=1e-12)

    @pytest.mark.req("M2.compare.gain")
    def test_each_factor_is_the_point_students_t_leaves_five_percent_above_rounded_to_three_places(self):
        def density(x: float, freedom: int) -> float:
            scale = math.gamma((freedom + 1) / 2) / (math.sqrt(freedom * math.pi) * math.gamma(freedom / 2))
            return scale * (1 + x * x / freedom) ** (-(freedom + 1) / 2)

        def below(x: float, freedom: int, steps: int = 2000) -> float:
            width = x / steps
            edges = sum(density(i * width, freedom) for i in range(1, steps))
            middles = sum(density((i + 0.5) * width, freedom) for i in range(steps))
            return 0.5 + (density(0, freedom) + density(x, freedom) + 2 * edges + 4 * middles) * width / 6

        assert len(compare.ONE_SIDED_95) == 30
        for freedom, factor in enumerate(compare.ONE_SIDED_95, 1):
            assert below(factor - 0.0006, freedom) < 0.95 < below(factor + 0.0006, freedom), freedom


def _without(record: dict, key: str) -> dict:
    return {name: value for name, value in record.items() if name != key}


RUN = run("B", 1, "b1")
SPEC_REFUSED = "cpu_memory_spec is not null or a speed with what it applies to and its source"
REFUSED = [
    ("[1, 2]", "not a JSON object"),
    ('"run"', "not a JSON object"),
    (json.dumps({**RUN, "schema": 2}), "schema is not 1"),
    (json.dumps({**RUN, "schema": True}), "schema is not 1"),
    (json.dumps({**RUN, "schema": 1.0}), "schema is not 1"),
    (json.dumps(_without(RUN, "schema")), "schema is not 1"),
    (json.dumps({**RUN, "record": "note"}), "record is not inventory, plan or run"),
    (json.dumps({**RUN, "record": ["run"]}), "record is not inventory, plan or run"),
    (json.dumps(_without(RUN, "record")), "record is not inventory, plan or run"),
    (json.dumps({**RUN, "serial": "X1", "command": "rm"}), "unknown field command"),
    (json.dumps({**INVENTORY, "serial": "X1"}), "unknown field serial"),
    (json.dumps(_without(RUN, "boot")), "boot is missing"),
    (json.dumps(_without(RUN, "completed")), "completed is missing"),
    (json.dumps(_without(PLAN, "guardrails")), "guardrails is missing"),
    (json.dumps(_without(INVENTORY, "cpu_memory_spec")), "cpu_memory_spec is missing"),
    (json.dumps({**RUN, "origin": "reported"}), "origin is not measured or synthetic"),
    (json.dumps({**RUN, "context": {}}), "context is not a mapping of what was held fixed"),
    (json.dumps({**RUN, "context": {"bios": ["1.20"]}}), "context is not a mapping of what was held fixed"),
    (json.dumps({**RUN, "profile": ""}), "profile is not a short text"),
    (json.dumps({**RUN, "profile": "B" * 201}), "profile is not a short text"),
    (json.dumps({**RUN, "profile": "B\u001b[31m"}), "profile is not a short text"),
    (json.dumps({**RUN, "profile": 7}), "profile is not a short text"),
    (json.dumps({**RUN, "requested": {}}), "requested is not a mapping of settings"),
    (json.dumps({**RUN, "requested": {"speed_mt": True}}), "requested is not a mapping of settings"),
    (json.dumps({**RUN, "requested": {"speed_mt": 1e13}}), "requested is not a mapping of settings"),
    (json.dumps({**RUN, "requested": {"speed_mt": -1e13}}), "requested is not a mapping of settings"),
    (json.dumps({**RUN, "observed": {}}), "observed is not null or a mapping of settings"),
    (json.dumps({**RUN, "observed": "same"}), "observed is not null or a mapping of settings"),
    (
        json.dumps({**RUN, "spd_checksums": {"DIMM_A1": "fine"}}),
        "spd_checksums is not a mapping of slots to ok, mismatch or not checked",
    ),
    (
        json.dumps({**RUN, "spd_checksums": ["ok"]}),
        "spd_checksums is not a mapping of slots to ok, mismatch or not checked",
    ),
    (json.dumps({**RUN, "boot": 3}), "boot is not null or a boot id"),
    (json.dumps({**RUN, "phase": "final"}), "phase is not discovery or confirmation"),
    (json.dumps({**RUN, "block": 0}), "block is not a block number from 1"),
    (json.dumps({**RUN, "block": 1.0}), "block is not a block number from 1"),
    (json.dumps({**RUN, "block": True}), "block is not a block number from 1"),
    (json.dumps({**RUN, "completed": 1}), "completed is not true or false"),
    (
        json.dumps({**RUN, "error_sources": {"EDAC": "yes"}}),
        "error_sources is not a mapping of error sources to whether each was read",
    ),
    (
        json.dumps({**RUN, "error_sources": []}),
        "error_sources is not a mapping of error sources to whether each was read",
    ),
    (json.dumps({**RUN, "errors": "none"}), "errors is not a list of short texts"),
    (json.dumps({**RUN, "errors": [""]}), "errors is not a list of short texts"),
    (json.dumps({**RUN, "metrics": {"tokens_per_s": []}}), "metrics is not a mapping of metrics to their samples"),
    (json.dumps({**RUN, "metrics": {"tokens_per_s": 100.0}}), "metrics is not a mapping of metrics to their samples"),
    (json.dumps({**RUN, "metrics": {"tokens_per_s": ["100"]}}), "metrics is not a mapping of metrics to their samples"),
    (json.dumps({**RUN, "metrics": {"tokens_per_s": [True]}}), "metrics is not a mapping of metrics to their samples"),
    (json.dumps({**RUN, "metrics": [1.0]}), "metrics is not a mapping of metrics to their samples"),
    (json.dumps(RUN).replace("[100.0]", "[NaN]", 1), "metrics is not a mapping of metrics to their samples"),
    (json.dumps(RUN).replace("[100.0]", "[Infinity]", 1), "metrics is not a mapping of metrics to their samples"),
    (
        json.dumps(RUN).replace("[100.0]", "[1" + "0" * 400 + "]", 1),
        "metrics is not a mapping of metrics to their samples",
    ),
    (json.dumps(RUN)[:-1] + ', "boot": "b2"}', "boot is given twice"),
    (json.dumps({**PLAN, "candidate": "A"}), "baseline and candidate are one profile"),
    (json.dumps({**PLAN, "minimum_blocks": 1}), "minimum_blocks is not a whole number from 2"),
    (json.dumps({**PLAN, "minimum_blocks": 3.0}), "minimum_blocks is not a whole number from 2"),
    (
        json.dumps({**PLAN, "primary": {**PLAN["primary"], "useful_gain_percent": -1}}),
        "primary is not a metric with its useful gain",
    ),
    (
        json.dumps({**PLAN, "primary": {**PLAN["primary"], "higher_is_better": 1}}),
        "primary is not a metric with its useful gain",
    ),
    (json.dumps({**PLAN, "primary": {**PLAN["primary"], "note": "x"}}), "primary is not a metric with its useful gain"),
    (json.dumps({**PLAN, "primary": PLAN["guardrails"][0]}), "primary is not a metric with its useful gain"),
    (
        json.dumps({**PLAN, "guardrails": [PLAN["primary"]]}),
        "guardrails is not a list of metrics with their tolerated loss",
    ),
    (json.dumps({**PLAN, "guardrails": {}}), "guardrails is not a list of metrics with their tolerated loss"),
    (json.dumps({**INVENTORY, "modules": []}), "modules is not a list of modules"),
    (
        json.dumps({**INVENTORY, "modules": [{**INVENTORY["modules"][0], "serial": "X1"}]}),
        "modules is not a list of modules",
    ),
    (
        json.dumps({**INVENTORY, "modules": [{**INVENTORY["modules"][0], "ranks": "two"}]}),
        "modules is not a list of modules",
    ),
    (
        json.dumps({**INVENTORY, "modules": [_without(INVENTORY["modules"][0], "ranks")]}),
        "modules is not a list of modules",
    ),
    (json.dumps({**INVENTORY, "clocks_mhz": {"FCLK": "2000"}}), "clocks_mhz is not a mapping of clocks to MHz"),
    (json.dumps({**INVENTORY, "clocks_mhz": [2000]}), "clocks_mhz is not a mapping of clocks to MHz"),
    (
        json.dumps({**INVENTORY, "cpu_memory_spec": {"speed_mt": 5600}}),
        "cpu_memory_spec is not null or a speed with what it applies to and its source",
    ),
    (
        json.dumps({**INVENTORY, "cpu_memory_spec": {**INVENTORY["cpu_memory_spec"], "speed_mt": "5600"}}),
        "cpu_memory_spec is not null or a speed with what it applies to and its source",
    ),
    *[
        (json.dumps({**INVENTORY, "cpu_memory_spec": value}), SPEC_REFUSED)
        for value in (
            5,
            ["speed_mt", "applies_to", "source"],
            {**INVENTORY["cpu_memory_spec"], "applies_to": ""},
            {**INVENTORY["cpu_memory_spec"], "source": ""},
        )
    ],
    *[
        (json.dumps({**INVENTORY, "modules": value}), "modules is not a list of modules")
        for value in (
            5,
            [5],
            [list(INVENTORY["modules"][0])],
            [{**INVENTORY["modules"][0], "slot": ""}],
            [{**INVENTORY["modules"][0], "part": ""}],
        )
    ],
    (json.dumps({**INVENTORY, "clocks_mhz": {"": 2000}}), "clocks_mhz is not a mapping of clocks to MHz"),
    *[
        (json.dumps({**PLAN, "primary": value}), "primary is not a metric with its useful gain")
        for value in (
            5,
            list(PLAN["primary"]),
            {**PLAN["primary"], "metric": ""},
            {**PLAN["primary"], "useful_gain_percent": True},
        )
    ],
    (json.dumps({**RUN, "context": {"": "1.20"}}), "context is not a mapping of what was held fixed"),
    (json.dumps({**RUN, "metrics": {"": [100.0]}}), "metrics is not a mapping of metrics to their samples"),
    (
        json.dumps({**RUN, "spd_checksums": {"": "ok"}}),
        "spd_checksums is not a mapping of slots to ok, mismatch or not checked",
    ),
    (
        json.dumps({**RUN, "error_sources": {"": True}}),
        "error_sources is not a mapping of error sources to whether each was read",
    ),
]


class TestRecords:
    @pytest.mark.req("M2.compare.records")
    @pytest.mark.parametrize(("text", "why"), REFUSED, ids=[why[:40] + str(n) for n, (_, why) in enumerate(REFUSED)])
    def test_a_text_that_is_not_one_whole_record_is_refused_with_the_first_thing_wrong(self, text, why):
        with pytest.raises(compare.Unread) as refused:
            compare.parse(text)
        assert str(refused.value) == why

    @pytest.mark.req("M2.compare.records")
    @pytest.mark.parametrize("text", ["", "{", '{"schema": 1,}', "{'schema': 1}", "schema: 1"])
    def test_a_text_that_is_not_json_is_refused_with_the_parsers_reason(self, text):
        with pytest.raises(compare.Unread) as refused:
            compare.parse(text)
        assert re.fullmatch(r"not JSON: .+: line 1 column \d+ \(char \d+\)", str(refused.value))

    @pytest.mark.req("M2.compare.records")
    def test_a_text_nested_deeper_than_the_reader_goes_is_refused(self):
        given = threading.stack_size(1 << 20)
        try:
            with ThreadPoolExecutor(1) as one_mib_of_stack, pytest.raises(compare.Unread) as refused:
                one_mib_of_stack.submit(compare.parse, "[" * 200_000).result()
        finally:
            threading.stack_size(given)
        assert str(refused.value) == "nested too deep"

    @pytest.mark.req("M2.compare.records")
    def test_whole_records_are_read_as_given_with_what_may_be_unknown_as_null(self):
        assert compare.parse(json.dumps(RUN)) == RUN
        assert compare.parse(json.dumps(PLAN)) == PLAN
        assert compare.parse(json.dumps(INVENTORY)) == INVENTORY
        lost = run("B", 1, None, observed=None, error_sources={}, spd_checksums={}, metrics={}, errors=["hang"])
        assert compare.parse(json.dumps(lost)) == lost
        bare = {**INVENTORY, "cpu_memory_spec": None, "clocks_mhz": {}}
        bare["modules"] = [{**INVENTORY["modules"][0], "size_gb": None, "ranks": None, "base_speed_mt": None}]
        assert compare.parse(json.dumps(bare)) == bare

    @pytest.mark.req("M2.compare.records")
    def test_the_bounds_are_the_last_values_read(self, monkeypatch):
        compare.parse(json.dumps({**RUN, "profile": "B" * 200, "requested": {"speed_mt": 1e12, "low": -1e12}}))
        monkeypatch.setattr(compare, "MAX_SAMPLES", 3)
        compare.parse(json.dumps({**RUN, "metrics": {"tokens_per_s": [1, 2, 3]}}))
        with pytest.raises(compare.Unread):
            compare.parse(json.dumps({**RUN, "metrics": {"tokens_per_s": [1, 2, 3, 4]}}))

    @pytest.mark.req("M2.compare.records")
    def test_a_metric_holds_a_hundred_thousand_samples_and_not_one_more(self):
        compare.parse(json.dumps({**RUN, "metrics": {"tokens_per_s": [1.0] * 100_000}}))
        with pytest.raises(compare.Unread):
            compare.parse(json.dumps({**RUN, "metrics": {"tokens_per_s": [1.0] * 100_001}}))

    @pytest.mark.req("M2.compare.command")
    def test_an_unread_file_without_any_run_is_an_incomplete_result_not_a_missing_run(self):
        assert shown(unread=("plan.json: not JSON",)) == [
            "Not read: plan.json: not JSON",
            "Result: incomplete: a file was not read. No change applied.",
        ]

    @pytest.mark.req("M2.compare.inventory")
    def test_an_inventory_without_a_specification_says_so_even_when_a_configured_speed_is_unknown(self):
        unknown = {**INVENTORY["modules"][0], "configured_speed_mt": None}
        lines = shown({**INVENTORY, "clocks_mhz": {}, "modules": [unknown], "cpu_memory_spec": None})
        assert lines[-2] == "  CPU memory specification: not given"

    @pytest.mark.req("M2.compare.inventory")
    def test_the_inventory_says_what_is_unknown_and_how_the_configured_speed_stands_to_the_specification(self):
        spec = INVENTORY["cpu_memory_spec"]
        module = INVENTORY["modules"][0]
        unknown = {**module, "size_gb": None, "ranks": None, "base_speed_mt": None, "configured_speed_mt": None}

        def last(**changes) -> list[str]:
            return shown({**INVENTORY, "clocks_mhz": {}, **changes})[1:-1]

        assert last(modules=[module], cpu_memory_spec=None) == [
            "  DIMM_A1: PART-1, 32 GB, ranks 2, base 5600 MT/s, configured 6000 MT/s",
            "  CPU memory specification: not given",
        ]
        assert last(modules=[module, unknown]) == [
            "  DIMM_A1: PART-1, 32 GB, ranks 2, base 5600 MT/s, configured 6000 MT/s",
            "  DIMM_A1: PART-1, unknown, ranks unknown, base unknown, configured unknown",
            "  CPU memory specification: not compared, a configured speed is unknown",
        ]
        assert last(modules=[module], cpu_memory_spec={**spec, "speed_mt": 6000}) == [
            "  DIMM_A1: PART-1, 32 GB, ranks 2, base 5600 MT/s, configured 6000 MT/s",
            "  Within the CPU specification of 6000 MT/s for 2 modules per channel",
        ]
        slower = {**module, "configured_speed_mt": 5200}
        assert last(modules=[slower, module], cpu_memory_spec={**spec, "speed_mt": 5999.5})[-1] == (
            "  Above the CPU specification: configured 6000 MT/s, specified up to 5999.5 MT/s for 2 modules per channel"
            " (maker's product page)"
        )


def _files(tmp_path: Path, *records: dict) -> list[str]:
    names = []
    for number, record in enumerate(records):
        (tmp_path / f"{number}.json").write_text(json.dumps(record))
        names.append(str(tmp_path / f"{number}.json"))
    return names


class TestTheCommand:
    @pytest.mark.req("M2.compare.command")
    def test_compare_prints_what_the_files_show_and_ends_completed(self, tmp_path, capsys):
        names = _files(tmp_path, PLAN, *blocks(5.0, 6.0, 7.0))
        assert cli.cli_main(["compare", *names]) == cli.EXIT_COMPLETED
        said = capsys.readouterr()
        assert said.out.splitlines()[0] == SCOPE
        assert said.out.splitlines()[-1].startswith("Result: B measured better than A")
        assert said.err == ""

    @pytest.mark.req("M2.compare.command")
    def test_a_result_that_credits_nothing_still_ends_completed(self, tmp_path, capsys):
        assert cli.cmd_compare(_files(tmp_path, PLAN, *blocks(3.0, -2.0, 1.0))) == cli.EXIT_COMPLETED
        assert capsys.readouterr().out.splitlines()[-1] == f"Result: tie: the gain is inside the measured noise. {KEPT}"

    @pytest.mark.req("M2.compare.command")
    def test_a_file_that_cannot_be_read_is_named_with_its_reason_and_the_command_ends_refused(
        self, tmp_path, capsys, monkeypatch
    ):
        names = _files(tmp_path, PLAN, *blocks(5.0, 6.0, 7.0))
        (tmp_path / "broken.json").write_text('{"schema": 1')
        (tmp_path / "latin.json").write_bytes(b'{"schema": 1, "record": "r\xe9sum\xe9"}')
        (tmp_path / "folder").mkdir()
        (tmp_path / "big.json").write_text(json.dumps(PLAN) + " " * 5000)
        monkeypatch.setattr(compare, "MAX_RECORD_BYTES", (tmp_path / "big.json").stat().st_size - 1)
        extra = [str(tmp_path / name) for name in ("broken.json", "latin.json", "folder", "absent.json", "big.json")]
        assert cli.cmd_compare([*names, *extra]) == cli.EXIT_REFUSED
        said = capsys.readouterr().out.splitlines()
        assert said[0].startswith(f"Not read: {tmp_path}/broken.json: not JSON: ")
        assert said[1:] == [
            f"Not read: {tmp_path}/latin.json: not UTF-8",
            f"Not read: {tmp_path}/folder: not a file",
            f"Not read: {tmp_path}/absent.json: not a file",
            f"Not read: {tmp_path}/big.json: larger than {compare.MAX_RECORD_BYTES} bytes",
            "Result: incomplete: a file was not read. No change applied.",
        ]

    @pytest.mark.req("M2.compare.command")
    def test_a_file_of_a_mebibyte_is_read_and_one_byte_more_is_refused(self, tmp_path):
        text = json.dumps(PLAN)
        (tmp_path / "full.json").write_text(text + " " * (1_048_576 - len(text)))
        (tmp_path / "over.json").write_text(text + " " * (1_048_577 - len(text)))
        assert cli.read_record(tmp_path / "full.json") == PLAN
        assert cli.read_record(tmp_path / "over.json") == f"{tmp_path}/over.json: larger than 1048576 bytes"

    @pytest.mark.req("M2.compare.command")
    def test_a_file_of_exactly_the_largest_size_is_read(self, tmp_path, monkeypatch):
        (tmp_path / "plan.json").write_text(json.dumps(PLAN))
        monkeypatch.setattr(compare, "MAX_RECORD_BYTES", (tmp_path / "plan.json").stat().st_size)
        assert cli.read_record(tmp_path / "plan.json") == PLAN

    def test_a_file_the_system_refuses_to_open_is_named_with_the_systems_reason(self, tmp_path, monkeypatch):
        (tmp_path / "plan.json").write_text(json.dumps(PLAN))

        def refuse(*_args, **_kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(Path, "open", refuse)
        assert cli.read_record(tmp_path / "plan.json") == f"{tmp_path}/plan.json: Permission denied"

    @pytest.mark.req("M2.compare.command")
    @pytest.mark.parametrize("rest", [[], ["--write", "plan.json"], ["plan.json", "-x"]])
    def test_compare_without_files_or_with_an_option_reads_nothing_and_ends_refused(self, rest, capsys, monkeypatch):
        monkeypatch.setattr(cli, "read_record", lambda path: pytest.fail(f"read {path}"))
        assert cli.cmd_compare(rest) == cli.EXIT_REFUSED
        said = capsys.readouterr()
        assert (said.out, said.err) == ("", "corecycler compare: needs the record files to read and takes no option\n")

    @pytest.mark.req("M2.compare.command")
    def test_the_usage_names_compare_and_that_it_changes_nothing(self):
        usage = " ".join(cli.USAGE.split())
        assert "corecycler compare FILE... read memory comparison records, one JSON object per file" in usage
        assert "reads no hardware, changes nothing" in usage
        assert "compare" in cli.COMMANDS


class TestTheDocs:
    @pytest.mark.req("M2.compare.records")
    def test_every_record_the_usage_doc_shows_is_one_the_reader_takes(self):
        text = (Path(__file__).parent.parent / "docs" / "usage.md").read_text()
        section = text.split("## Comparing memory profiles from files", 1)[1].split("\n## ", 1)[0]
        records = [compare.parse(block) for block in re.findall(r"```json\n(.*?)```", section, re.DOTALL)]
        assert sorted(record["record"] for record in records) == ["inventory", "plan", "run"]

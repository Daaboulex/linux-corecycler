"""Tests for history.context — tuning context capture and comparison."""

from __future__ import annotations

import errno
import hashlib
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from corecycler.history.context import (
    Setup,
    TuningContextRecord,
    capture_system_context,
    compute_co_hash,
    detect_bios_change,
    find_or_create_context,
    read_bios_version,
    read_setup,
    told_apart_by_less,
    tuning_context,
)
from corecycler.history.db import HistoryDB, RunRecord


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


class TestComputeCoHash:
    def test_deterministic(self):
        h1 = compute_co_hash({0: -30, 1: -20, 2: -25})
        h2 = compute_co_hash({0: -30, 1: -20, 2: -25})
        assert h1 == h2
        assert len(h1) == len(hashlib.sha256().hexdigest())

    def test_order_independent(self):
        h1 = compute_co_hash({0: -30, 1: -20})
        h2 = compute_co_hash({1: -20, 0: -30})
        assert h1 == h2

    def test_different_values_different_hash(self):
        h1 = compute_co_hash({0: -30, 1: -20})
        h2 = compute_co_hash({0: -30, 1: -25})
        assert h1 != h2

    def test_empty_offsets(self):
        assert compute_co_hash({}) == ""

    def test_none_values_excluded(self):
        h1 = compute_co_hash({0: -30, 1: None, 2: -20})
        h2 = compute_co_hash({0: -30, 2: -20})
        assert h1 == h2

    def test_all_none_is_empty(self):
        assert compute_co_hash({0: None, 1: None}) == ""

    @pytest.mark.req("RUN.setup")
    @pytest.mark.parametrize(
        ("limits", "others"),
        [((225.0, None, None), None), (None, {"scalar": 1.0})],
        ids=["only a limit was read", "only the scalar was read"],
    )
    def test_a_setup_whose_co_was_not_read_is_told_by_what_was(self, limits, others):
        alone = compute_co_hash({}, limits, others)
        assert len({"", alone, compute_co_hash({0: -30}, limits, others)}) == 3


class TestReadBiosVersion:
    def test_reads_from_file(self, tmp_path):
        bios_file = tmp_path / "bios_version"
        bios_file.write_text("2101\n")
        assert read_bios_version(bios_file) == "2101"

    def test_missing_file(self, tmp_path):
        assert read_bios_version(tmp_path / "nonexistent") == ""

    @pytest.mark.req("T22.F19")
    def test_a_version_that_cannot_be_read_says_unreadable_with_its_reason(self, tmp_path):
        bios = tmp_path / "bios_version"
        bios.mkdir()
        assert read_bios_version(bios) == f"unreadable: {os.strerror(errno.EISDIR)}"

    def test_strips_whitespace(self, tmp_path):
        bios_file = tmp_path / "bios_version"
        bios_file.write_text("  2101  \n")
        assert read_bios_version(bios_file) == "2101"


class TestCaptureSystemContext:
    def test_without_smu(self, tmp_path):
        bios_file = tmp_path / "bios_version"
        bios_file.write_text("2101")

        ctx = capture_system_context(smu=None, num_cores=0, bios_path=bios_file)
        assert ctx.bios_version == "2101"
        assert ctx.co_offsets_json == "{}"
        assert ctx.co_hash == ""
        assert ctx.pbo_scalar is None
        assert ctx.boost_limit_mhz is None

    def test_without_smu_no_bios(self, tmp_path):
        ctx = capture_system_context(smu=None, num_cores=0, bios_path=tmp_path / "missing")
        assert ctx.bios_version == ""
        assert ctx.co_hash == ""


class TestFindOrCreateContext:
    def test_creates_new(self, db):
        ctx = TuningContextRecord(
            bios_version="2101",
            co_offsets_json='{"0":-30,"1":-20}',
            co_hash=compute_co_hash({0: -30, 1: -20}),
        )
        ctx_id = find_or_create_context(db, ctx)
        assert ctx_id > 0

        fetched = db.get_context(ctx_id)
        assert fetched.bios_version == "2101"

    def test_finds_existing(self, db):
        co_hash = compute_co_hash({0: -30, 1: -20})
        ctx1 = TuningContextRecord(
            bios_version="2101",
            co_offsets_json='{"0":-30,"1":-20}',
            co_hash=co_hash,
        )
        id1 = find_or_create_context(db, ctx1)

        ctx2 = TuningContextRecord(
            bios_version="2101",
            co_offsets_json='{"0":-30,"1":-20}',
            co_hash=co_hash,
        )
        id2 = find_or_create_context(db, ctx2)

        assert id1 == id2

    def test_different_bios_creates_new(self, db):
        co_hash = compute_co_hash({0: -30})
        id1 = find_or_create_context(
            db,
            TuningContextRecord(bios_version="2101", co_hash=co_hash),
        )
        id2 = find_or_create_context(
            db,
            TuningContextRecord(bios_version="2201", co_hash=co_hash),
        )
        assert id1 != id2

    def test_different_co_creates_new(self, db):
        id1 = find_or_create_context(
            db,
            TuningContextRecord(
                bios_version="2101",
                co_hash=compute_co_hash({0: -30}),
            ),
        )
        id2 = find_or_create_context(
            db,
            TuningContextRecord(
                bios_version="2101",
                co_hash=compute_co_hash({0: -40}),
            ),
        )
        assert id1 != id2


class TestDetectBiosChange:
    def test_no_previous_contexts(self, db, tmp_path):
        bios_file = tmp_path / "bios_version"
        bios_file.write_text("2101")
        assert detect_bios_change(db, bios_path=bios_file) is None

    def test_same_bios(self, db, tmp_path):
        db.create_context(TuningContextRecord(bios_version="2101"))

        bios_file = tmp_path / "bios_version"
        bios_file.write_text("2101")
        assert detect_bios_change(db, bios_path=bios_file) is None

    def test_different_bios(self, db, tmp_path):
        old, new = "2101", "2201"
        db.create_context(TuningContextRecord(bios_version=old))

        bios_file = tmp_path / "bios_version"
        bios_file.write_text(new)
        assert detect_bios_change(db, bios_path=bios_file) == f"BIOS changed: {old} -> {new}"

    @pytest.mark.req("T22.F19")
    @pytest.mark.parametrize(
        ("stored", "read", "said"),
        [
            ("", "F12", "BIOS version F12, none recorded before, so a change cannot be judged"),
            ("F12", "", "BIOS version absent, F12 recorded before, so a change cannot be judged"),
        ],
        ids=["not-recorded-before", "absent-now"],
    )
    def test_a_version_missing_on_either_side_says_so_and_judges_no_change(self, db, tmp_path, stored, read, said):
        db.create_context(TuningContextRecord(bios_version=stored))
        bios = tmp_path / "bios_version"
        if read:
            bios.write_text(f"{read}\n")
        assert detect_bios_change(db, bios_path=bios) == said

    @pytest.mark.req("T22.F19")
    @pytest.mark.parametrize(
        ("read", "said"), [("F11", None), ("F12", "BIOS changed: F11 -> F12")], ids=["same", "moved"]
    )
    def test_a_newest_context_without_a_version_is_judged_against_the_last_recorded(self, db, tmp_path, read, said):
        db.create_context(TuningContextRecord(bios_version="F11"))
        db.create_context(TuningContextRecord(bios_version=""))
        bios = tmp_path / "bios_version"
        bios.write_text(f"{read}\n")
        assert detect_bios_change(db, bios_path=bios) == said

    @pytest.mark.req("T22.F19")
    def test_a_machine_that_still_gives_no_version_is_not_told_so_again(self, db, tmp_path):
        db.create_context(TuningContextRecord(bios_version="F11"))
        db.create_context(TuningContextRecord(bios_version=""))
        assert detect_bios_change(db, bios_path=tmp_path / "bios_version") is None

    @pytest.mark.req("T22.F19.used")
    @pytest.mark.parametrize("last", ["a run", "a tuner test"])
    def test_the_bios_is_judged_against_the_setup_last_tested_under_not_the_one_first_seen_last(
        self, db, tmp_path, last
    ):
        first, second = (db.create_context(TuningContextRecord(bios_version=version)) for version in ("F11", "F12"))
        db.create_run(RunRecord(context_id=second))
        if last == "a run":
            db.create_run(RunRecord(context_id=first))
        else:
            db.save_machine_session(
                1,
                status="paused",
                config_json="{}",
                machine_json="{}",
                boot_id="b",
                bios_version="F11",
                cpu_model="c",
                context_id=first,
            )
            db.insert_tuner_test(1, "b", 1, "search", None, "1t", 0, -3, "[]", "[0]", 60.0, "{}")
        bios = tmp_path / "bios_version"
        bios.write_text("F11\n")
        assert detect_bios_change(db, bios_path=bios) is None
        bios.write_text("F12\n")
        assert detect_bios_change(db, bios_path=bios) == "BIOS changed: F11 -> F12"

    @pytest.mark.req("T22.F19")
    @pytest.mark.parametrize("stored", ["F12", ""])
    def test_a_version_that_cannot_be_read_says_so_and_judges_no_change(self, db, tmp_path, stored):
        db.create_context(TuningContextRecord(bios_version=stored))
        bios = tmp_path / "bios_version"
        bios.mkdir()
        reason = os.strerror(errno.EISDIR)
        assert detect_bios_change(db, bios_path=bios) == (
            f"BIOS version unreadable: {reason}, so a change cannot be judged"
        )

    @pytest.mark.req("T22.F19")
    def test_a_version_that_cannot_be_read_is_no_tuning_context(self, db, tmp_path):
        db.create_context(TuningContextRecord(bios_version="F12"))
        bios = tmp_path / "bios_version"
        bios.mkdir()
        assert find_or_create_context(db, capture_system_context(bios_path=bios)) is None
        assert [ctx.bios_version for ctx in db.list_contexts()] == ["F12"]


class TestPowerLimitsInContext:
    """PBO power limits are part of the stability environment: the same CO
    profile can be stable at PPT 200 W and unstable at 230 W, so they join
    the context identity."""

    def test_hash_without_limits_is_legacy_identical(self):
        from corecycler.history.context import compute_co_hash

        offsets = {0: -30, 1: -20}
        assert compute_co_hash(offsets) == compute_co_hash(offsets, None)
        assert compute_co_hash(offsets) == compute_co_hash(offsets, (None, None, None))

    def test_limits_change_the_identity(self):
        from corecycler.history.context import compute_co_hash

        offsets = {0: -30, 1: -20}
        base = compute_co_hash(offsets)
        with_limits = compute_co_hash(offsets, (225.0, 190.0, 230.0))
        other_limits = compute_co_hash(offsets, (200.0, 160.0, 225.0))
        assert with_limits != base
        assert with_limits != other_limits

    def test_limits_hash_is_order_independent_and_rounded(self):
        from corecycler.history.context import compute_co_hash

        a = compute_co_hash({0: -30, 1: -20}, (225.04, 190.0, None))
        b = compute_co_hash({1: -20, 0: -30}, (225.0, 190.01, None))
        assert a == b

    def test_capture_records_limits(self, monkeypatch):
        import corecycler.smu.pmtable as pmtable_mod
        from corecycler.history.context import capture_system_context

        monkeypatch.setattr(pmtable_mod, "read_power_limits", lambda: (225.0, 190.0, 230.0))
        smu = MagicMock()
        smu.get_all_co_offsets.return_value = {0: -30}
        smu.get_pbo_scalar.return_value = 1.0
        smu.get_boost_limit.return_value = None
        smu.commands.get_curve_shaper_cmd = None
        ctx = capture_system_context(smu=smu, num_cores=1, bios_path=Path("/nonexistent"))
        assert ctx.ppt_limit_w == 225.0
        assert ctx.tdc_limit_a == 190.0
        assert ctx.edc_limit_a == 230.0
        from corecycler.history.context import compute_co_hash

        assert ctx.co_hash == compute_co_hash({0: -30}, (225.0, 190.0, 230.0), {"scalar": 1.0})

    def test_a_cpu_no_core_of_which_is_known_says_that_its_co_was_not_read(self):
        smu = MagicMock()
        smu.get_all_co_offsets.return_value = {}
        assert read_setup(smu, 0) == Setup(unread=("CO",))

    @pytest.mark.req("RUN.setup.older")
    def test_a_setup_stored_before_scalar_boost_and_shaper_counted_is_told_from_one_they_count_in(self, tmp_path):
        limits = (142.0, 110.0, 170.0)
        now = tuning_context(Setup(co={0: -30, 1: -20}, scalar=1.0, boost=5750, limits=limits), tmp_path / "bios")
        older = replace(now, co_hash=compute_co_hash({0: -30, 1: -20}, limits))
        assert (told_apart_by_less(now), told_apart_by_less(older)) == (False, True)
        assert told_apart_by_less(replace(older, pbo_scalar=None))
        assert told_apart_by_less(replace(older, boost_limit_mhz=None))
        assert not told_apart_by_less(replace(older, pbo_scalar=None, boost_limit_mhz=None))
        assert not any(told_apart_by_less(replace(older, co_offsets_json=text)) for text in ("", "[]", '{"x": 1}'))

    @pytest.mark.req("RUN.setup")
    def test_a_core_whose_co_was_not_read_is_left_out_of_what_a_setup_stores(self, tmp_path):
        assert tuning_context(Setup(co={0: -30, 1: None}), tmp_path / "bios").co_offsets_json == '{"0":-30}'

    @pytest.mark.req("RUN.setup")
    def test_a_curve_shaper_at_0_adds_nothing_to_the_identity_or_the_note_of_a_setup(self, tmp_path):
        without, at_0, off_0 = (
            tuning_context(Setup(co={0: -30}, shaper=shaper), tmp_path / "bios_version")
            for shaper in (None, "0", "Low -5/0/0")
        )
        assert (at_0.co_hash, at_0.notes) == (without.co_hash, "")
        assert off_0.co_hash != without.co_hash

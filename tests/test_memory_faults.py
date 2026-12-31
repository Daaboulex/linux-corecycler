"""What the kernel reported during a memory stress run, and which error sources were read."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from corecycler.engine import memory_faults
from corecycler.engine.detector import (
    CoreMachineCheck,
    ErrorDetector,
    KernelRead,
    KernelTrouble,
    ProgramFault,
    UnblamedMachineCheck,
)
from corecycler.engine.memory_faults import FaultWatch, Reported
from corecycler.host.edac import EDAC_NONE, edac_counts

if TYPE_CHECKING:
    from pathlib import Path

NO_EDAC = f"EDAC counters not read: {EDAC_NONE}"


def _mc(base: Path, name: str, corrected: object, uncorrected: object) -> None:
    (base / name).mkdir(parents=True, exist_ok=True)
    (base / name / "ce_count").write_text(f"{corrected}\n")
    (base / name / "ue_count").write_text(f"{uncorrected}\n")


class _Log:
    def __init__(self, *events, problem: str | None = None) -> None:
        self._read = KernelRead(tuple(events), problem)
        self.calls: list = []

    def reset(self) -> None:
        self.calls.append("reset")

    def read_new(self, *, final: bool = False) -> KernelRead:
        self.calls.append(("read", final))
        return self._read

    def close(self) -> None:
        self.calls.append("close")


def _watched(tmp_path: Path, *events, problem: str | None = None):
    log = _Log(*events, problem=problem)
    watch = FaultWatch(log, edac=tmp_path / "edac")
    watch.start()
    return watch, log


class TestEdacCounts:
    def test_a_machine_without_edac_says_no_controller_is_listed(self, tmp_path):
        assert edac_counts(tmp_path / "absent") == EDAC_NONE
        (tmp_path / "power").mkdir()
        (tmp_path / "mc_note").write_text("0\n")
        assert edac_counts(tmp_path) == EDAC_NONE

    @pytest.mark.req("T23.memory.faults")
    def test_each_controller_gives_its_corrected_and_uncorrected_totals(self, tmp_path):
        _mc(tmp_path, "mc1", 0, 1)
        _mc(tmp_path, "mc0", 2, 0)
        assert edac_counts(tmp_path) == {"mc0": (2, 0), "mc1": (0, 1)}

    @pytest.mark.parametrize("broken", ["ce_count", "ue_count"])
    def test_a_count_that_is_not_a_number_or_is_missing_names_its_controller(self, tmp_path, broken):
        _mc(tmp_path, "mc0", 0, 0)
        (tmp_path / "mc0" / broken).write_text("n/a\n")
        assert edac_counts(tmp_path).startswith("mc0 unreadable: ")
        (tmp_path / "mc0" / broken).unlink()
        assert edac_counts(tmp_path).startswith("mc0 unreadable: ")


class TestFaultWatch:
    @pytest.mark.req("T23.memory.faults")
    def test_machine_checks_are_errors_and_other_kernel_lines_are_trouble(self, tmp_path):
        watch, log = _watched(
            tmp_path,
            CoreMachineCheck(cpu=3, bank=4, corrected=True, message="CPU 3: corrected, bank 4", raw_ts=1.0),
            KernelTrouble(message="watchdog: BUG: soft lockup", raw_ts=2.0),
            UnblamedMachineCheck(logged_by_cpu=0, bank=18, corrected=False, message="bank 18: uncorrected", raw_ts=3.0),
            ProgramFault(process="stressapptest", pid=7, cpu=2, core=1, message="segfault at 0", raw_ts=4.0),
        )
        reported = watch.ended()
        assert reported.errors == ("machine check: CPU 3: corrected, bank 4", "machine check: bank 18: uncorrected")
        assert reported.trouble == (
            "kernel trouble: watchdog: BUG: soft lockup",
            "program fault: stressapptest (pid 7), CPU 2, core 1: segfault at 0",
        )
        assert reported.sources == ("kernel log read", NO_EDAC)
        assert log.calls == ["reset", ("read", True), "close"]

    @pytest.mark.req("T23.memory.faults")
    @pytest.mark.parametrize(("logged", "more"), [(5, []), (6, [1]), (200, [195])])
    def test_a_flood_is_told_by_its_first_five_and_the_number_of_the_rest(self, tmp_path, logged, more):
        checks = [CoreMachineCheck(cpu=n, bank=4, corrected=True, message=f"CPU {n}", raw_ts=n) for n in range(logged)]
        faults = [KernelTrouble(message=f"fault {n}", raw_ts=n) for n in range(logged)]
        _mc(tmp_path / "edac", "mc0", 0, 0)
        watch, _ = _watched(tmp_path, *checks, *faults)
        _mc(tmp_path / "edac", "mc0", logged, 0)
        reported = watch.ended()
        assert reported.errors == (
            *(f"machine check: CPU {n}" for n in range(5)),
            *(f"and {rest} more machine checks" for rest in more),
            f"EDAC mc0 counted {logged} corrected and 0 uncorrected memory errors",
        )
        assert reported.trouble == (
            *(f"kernel trouble: fault {n}" for n in range(5)),
            *(f"and {rest} more kernel reports" for rest in more),
        )

    @pytest.mark.req("T23.memory.faults")
    def test_a_report_that_repeats_is_told_once_with_its_count(self, tmp_path):
        repeated = ["CPU 24", "CPU 25", *["CPU 24"] * 210, "CPU 1", "CPU 2", "CPU 3", "CPU 4", "CPU 5", "CPU 4"]
        checks = [CoreMachineCheck(cpu=0, bank=21, corrected=True, message=said, raw_ts=1.0) for said in repeated]
        watch, _ = _watched(tmp_path, *checks)
        assert watch.ended().errors == (
            "machine check: CPU 24 (211 times)",
            "machine check: CPU 25",
            "machine check: CPU 1",
            "machine check: CPU 2",
            "machine check: CPU 3",
            "and 3 more machine checks",
        )

    @pytest.mark.req("T23.memory.faults")
    def test_a_kernel_log_that_lost_records_says_so_and_keeps_what_it_read(self, tmp_path):
        event = CoreMachineCheck(cpu=1, bank=0, corrected=True, message="CPU 1: corrected", raw_ts=1.0)
        watch, _ = _watched(tmp_path, event, problem="kernel log overran; records lost")
        reported = watch.ended()
        assert reported.errors == ("machine check: CPU 1: corrected",)
        assert reported.sources[0] == "kernel log not read whole: kernel log overran; records lost"

    def test_the_real_reader_names_a_kernel_log_it_cannot_open_and_reads_an_empty_one(self, tmp_path):
        watch = FaultWatch(ErrorDetector(kmsg=tmp_path / "absent"), edac=tmp_path / "edac")
        watch.start()
        unread = watch.ended().sources[0]
        assert unread.startswith(f"kernel log not read whole: kernel log {tmp_path / 'absent'} unreadable: ")
        (tmp_path / "kmsg").write_bytes(b"")
        watch = FaultWatch(ErrorDetector(kmsg=tmp_path / "kmsg"), edac=tmp_path / "edac")
        watch.start()
        assert watch.ended() == Reported((), (), ("kernel log read", NO_EDAC))

    @pytest.mark.req("T23.memory.faults")
    def test_a_watch_given_no_kernel_log_reads_the_systems_own(self, tmp_path, monkeypatch):
        log = _Log()
        monkeypatch.setattr(memory_faults, "ErrorDetector", lambda: log)
        watch = FaultWatch(edac=tmp_path / "edac")
        watch.start()
        assert watch.ended() == Reported((), (), ("kernel log read", NO_EDAC))
        assert log.calls == ["reset", ("read", True), "close"]

    @pytest.mark.req("T23.memory.faults")
    def test_a_watch_ended_before_it_started_says_the_counters_were_not_read_at_the_start(self, tmp_path):
        _mc(tmp_path / "edac", "mc0", 3, 1)
        reported = FaultWatch(_Log(), edac=tmp_path / "edac").ended()
        assert (reported.errors, reported.sources[1]) == ((), f"EDAC counters not read at the start: {EDAC_NONE}")

    @pytest.mark.req("T23.memory.faults")
    def test_a_corrected_error_the_kernel_kept_to_itself_is_an_error_of_the_run(self, tmp_path):
        kmsg = tmp_path / "kmsg"
        kmsg.write_bytes(b"")
        _mc(tmp_path / "edac", "mc0", 0, 0)
        watch = FaultWatch(ErrorDetector(kmsg=kmsg), edac=tmp_path / "edac")
        watch.start()
        kmsg.write_text("6,100,1234567890,-;mce: [Hardware Error]: Machine check events logged\n")
        assert watch.ended() == Reported(
            ("machine check: mce: [Hardware Error]: Machine check events logged, with no details",),
            (),
            ("kernel log read", "EDAC counters read (mc0)"),
        )

    @pytest.mark.req("T23.memory.earlier")
    def test_each_reading_tells_what_came_since_the_one_before(self, tmp_path):
        def machine_check(cpu: int) -> str:
            return (
                f"6,{cpu},{cpu}000000,-;mce: [Hardware Error]: CPU {cpu}: Machine Check: 0 Bank 5: 9c00000000000108\n"
            )

        kmsg = tmp_path / "kmsg"
        kmsg.write_bytes(b"")
        _mc(tmp_path / "edac", "mc0", 2, 0)
        watch = FaultWatch(ErrorDetector(kmsg=kmsg), edac=tmp_path / "edac")
        watch.start()
        told = []
        for cpu, counted in ((3, 5), (4, 6)):
            with kmsg.open("a") as log:
                log.write(machine_check(cpu))
            _mc(tmp_path / "edac", "mc0", counted, 0)
            reported = watch.so_far() if cpu == 3 else watch.ended()
            told.append((len(reported.errors), f"CPU {cpu}" in reported.errors[0], reported.errors[1]))
        assert told == [
            (2, True, "EDAC mc0 counted 3 corrected and 0 uncorrected memory errors"),
            (2, True, "EDAC mc0 counted 1 corrected and 0 uncorrected memory errors"),
        ]

    def test_closing_the_watch_closes_the_kernel_log(self, tmp_path):
        watch, log = _watched(tmp_path)
        watch.close()
        assert log.calls == ["reset", "close"]


class TestEdacDuringARun:
    def _run(self, tmp_path, before, after):
        edac = tmp_path / "edac"
        for name, counts in before.items():
            _mc(edac, name, *counts)
        watch, _ = _watched(tmp_path)
        for name, counts in after.items():
            _mc(edac, name, *counts)
        return watch.ended()

    @pytest.mark.req("T23.memory.faults")
    @pytest.mark.parametrize(
        ("after", "counted"),
        [
            ((3, 0), "EDAC mc0 counted 1 corrected and 0 uncorrected memory errors"),
            ((2, 1), "EDAC mc0 counted 0 corrected and 1 uncorrected memory errors"),
            ((5, 4), "EDAC mc0 counted 3 corrected and 4 uncorrected memory errors"),
        ],
    )
    def test_a_counter_that_rose_is_an_error_naming_its_controller_and_both_rises(self, tmp_path, after, counted):
        reported = self._run(tmp_path, {"mc0": (2, 0), "mc1": (7, 7)}, {"mc0": after})
        assert reported.errors == (counted,)
        assert reported.sources == ("kernel log read", "EDAC counters read (mc0, mc1)")

    def test_counters_that_stayed_are_no_error(self, tmp_path):
        reported = self._run(tmp_path, {"mc0": (2, 9)}, {})
        assert (reported.errors, reported.sources[1]) == ((), "EDAC counters read (mc0)")

    @pytest.mark.req("T23.memory.faults")
    @pytest.mark.parametrize("after", [(1, 9), (2, 8), (9, 0)])
    def test_a_counter_that_fell_was_reset_and_nothing_is_compared(self, tmp_path, after):
        reported = self._run(tmp_path, {"mc0": (2, 9)}, {"mc0": after})
        assert (reported.errors, reported.sources[1]) == (
            (),
            "EDAC counters not compared: mc0 was reset during the run",
        )

    def test_a_controller_that_appeared_is_not_compared(self, tmp_path):
        reported = self._run(tmp_path, {"mc0": (0, 0)}, {"mc1": (4, 4)})
        assert (reported.errors, reported.sources[1]) == (
            (),
            "EDAC counters not compared: mc1 appeared during the run",
        )

    def test_counters_unread_at_the_start_or_at_the_end_say_which(self, tmp_path):
        reported = self._run(tmp_path, {}, {"mc0": (4, 4)})
        assert (reported.errors, reported.sources[1]) == ((), f"EDAC counters not read at the start: {EDAC_NONE}")
        reported = self._run(tmp_path / "second", {"mc0": (0, 0)}, {"mc0": ("n/a", 1)})
        assert reported.errors == ()
        assert reported.sources[1].startswith("EDAC counters not read: mc0 unreadable: ")

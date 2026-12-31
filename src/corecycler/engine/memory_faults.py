"""What the kernel reported about hardware while a memory stress run ran, and which of its error sources were read."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from corecycler.engine.detector import (
    CoreMachineCheck,
    ErrorDetector,
    KernelTrouble,
    UnblamedMachineCheck,
)
from corecycler.host.edac import EDAC_MC, EDAC_NONE, EdacCounts, edac_counts

if TYPE_CHECKING:
    from pathlib import Path


REPORTS_NAMED = 5


@dataclass(frozen=True, slots=True)
class Reported:
    errors: tuple[str, ...] = ()
    trouble: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()


def _named(reports: list[str], kind: str) -> list[str]:
    told = list(Counter(reports).items())
    lines = [text if times == 1 else f"{text} ({times} times)" for text, times in told[:REPORTS_NAMED]]
    more = sum(times for _, times in told[REPORTS_NAMED:])
    return [*lines, f"and {more} more {kind}"] if more else lines


def _edac_report(before: EdacCounts | str, after: EdacCounts | str) -> tuple[list[str], str]:
    if isinstance(after, str):
        return [], f"EDAC counters not read: {after}"
    if isinstance(before, str):
        return [], f"EDAC counters not read at the start: {before}"
    errors: list[str] = []
    for name, (corrected, uncorrected) in after.items():
        if name not in before:
            return [], f"EDAC counters not compared: {name} appeared during the run"
        rose = (corrected - before[name][0], uncorrected - before[name][1])
        if min(rose) < 0:
            return [], f"EDAC counters not compared: {name} was reset during the run"
        if max(rose) > 0:
            errors.append(f"EDAC {name} counted {rose[0]} corrected and {rose[1]} uncorrected memory errors")
    return errors, f"EDAC counters read ({', '.join(after)})"


class FaultWatch:
    """Reads the kernel log and the EDAC counters from start() on; a reading tells what came since the one before."""

    def __init__(self, detector: ErrorDetector | None = None, edac: Path = EDAC_MC) -> None:
        self._detector = detector or ErrorDetector()
        self._edac = edac
        self._before: EdacCounts | str = EDAC_NONE

    def start(self) -> None:
        self._detector.reset()
        self._before = edac_counts(self._edac)

    def ended(self) -> Reported:
        reported = self.so_far()
        self._detector.close()
        return reported

    def so_far(self) -> Reported:
        read = self._detector.read_new(final=True)
        before, self._before = self._before, edac_counts(self._edac)
        errors: list[str] = []
        trouble: list[str] = []
        for event in read.events:
            match event:
                case CoreMachineCheck() | UnblamedMachineCheck():
                    errors.append(f"machine check: {event.message}")
                case KernelTrouble():
                    trouble.append(f"kernel trouble: {event.message}")
                case _:
                    trouble.append(f"program fault: {event.named}: {event.message}")
        counted, edac = _edac_report(before, self._before)
        kernel = "kernel log read" if read.problem is None else f"kernel log not read whole: {read.problem}"
        errors, trouble = _named(errors, "machine checks"), _named(trouble, "kernel reports")
        return Reported(tuple(errors + counted), tuple(trouble), (kernel, edac))

    def close(self) -> None:
        self._detector.close()

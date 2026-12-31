"""stressapptest stress backend: Google's memory stress testing tool.

Like every backend it runs indefinitely (-s 86400) and the Supervisor stops it.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from corecycler.engine.backends import register_backend
from corecycler.engine.memory_budget import memory_budget

from .base import LaneSignal, Outcome, StressBackend, StressConfig, StressMode, scan

if TYPE_CHECKING:
    from pathlib import Path

    from .base import FindingTable

_PAGE_MB = 1
_EMPTY_PAGES_NUMERATOR = 2
_EMPTY_PAGES_DENOMINATOR = 5
_SLOWEST_CHECK_MB_PER_S = 1000

ALLOCATION_REFUSALS: tuple[str, ...] = (
    "freepages < neededpages",
    "not enough pages for io",
    "failed to allocate memory",
    "no memory found to test",
)

FINDINGS: FindingTable = (
    (re.compile(r"miscompare", re.IGNORECASE), Outcome.COMPUTATION),
    (re.compile(r"hardware error", re.IGNORECASE), Outcome.COMPUTATION),
    (re.compile(r"Status: FAIL - test discovered HW problems"), Outcome.COMPUTATION),
    (re.compile(r"(?:found|with) [1-9]\d* hardware incidents?", re.IGNORECASE), Outcome.COMPUTATION),
    (re.compile(r"Status: FAIL - test encountered procedural errors"), Outcome.UNEXPLAINED),
    *((re.compile(re.escape(refusal), re.IGNORECASE), Outcome.NOT_STARTED) for refusal in ALLOCATION_REFUSALS),
)


@register_backend("stressapptest")
class StressapptestBackend(StressBackend):
    name = "stressapptest"

    @staticmethod
    def minimum_memory_mb(copy_threads: int) -> int:
        if copy_threads < 1:
            raise ValueError(f"stressapptest runs at least one copy thread, got {copy_threads}")
        empty_pages_needed = -(-copy_threads // _EMPTY_PAGES_NUMERATOR)
        return empty_pages_needed * _EMPTY_PAGES_DENOMINATOR * _PAGE_MB

    def get_command(self, config: StressConfig, work_dir: Path) -> list[str]:
        threads = max(1, config.threads)
        megabytes = self._room_for(threads) if config.memory_mb is None else config.memory_mb
        return [self.require_binary(), "-W", "-s", "86400", "-m", str(threads), "-M", str(megabytes)]

    def _room_for(self, copy_threads: int) -> int:
        """The size of a run nobody sized. Without one the tool asks for 94 % of all memory, in use or not."""
        budget = memory_budget(1, self.minimum_memory_mb(copy_threads))
        if not budget.fits:
            raise RuntimeError(f"Not enough free memory for {self.name}: {budget.describe()}")
        return budget.per_instance_mb

    def last_check_s(self, command: list[str]) -> float:
        """Told to stop, it goes through all its memory once more."""
        return int(command[command.index("-M") + 1]) / _SLOWEST_CHECK_MB_PER_S

    def findings(self, output: str, work_dir: Path) -> tuple[LaneSignal, ...]:
        return scan(output, FINDINGS)

    def get_supported_modes(self) -> list[StressMode]:
        return [StressMode.SSE]

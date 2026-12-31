"""stress-ng stress test backend."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from corecycler.engine.backends import register_backend

from .base import LaneSignal, Outcome, StressBackend, StressConfig, StressMode, scan

if TYPE_CHECKING:
    from pathlib import Path

    from .base import FindingTable

FINDINGS: FindingTable = (
    (re.compile(r"stress-ng: fail:(?!.*out of memory)"), Outcome.COMPUTATION),
    (re.compile(r"\(stressor failed\)"), Outcome.COMPUTATION),
    (re.compile(r"aborted early, no system resources"), Outcome.NOT_STARTED),
    (re.compile(r"choice '[^']*' not known"), Outcome.NOT_STARTED),
)

STRESSOR_SIGNAL: FindingTable = (
    (re.compile(r"stressor terminated with unexpected signal (?:4|7|8|11)\b"), Outcome.CPU_SIGNAL),
    (re.compile(r"stressor terminated with unexpected signal \d+"), Outcome.UNEXPLAINED),
)

FAILURE_SUMMARY: FindingTable = ((re.compile(r"unsuccessful run completed"), Outcome.COMPUTATION),)


@register_backend("stress-ng")
class StressNgBackend(StressBackend):
    name = "stress-ng"

    def get_command(self, config: StressConfig, work_dir: Path) -> list[str]:
        workers = str(config.threads)
        return [
            self.require_binary(),
            "--cpu",
            workers,
            "--cpu-method",
            "matrixprod",
            "--verify",
            "--abort",
            "--metrics-brief",
            "--temp-path",
            str(work_dir),
            # why: --cpu-method matrixprod checks no result, --matrix computes the same product twice and compares
            "--matrix",
            workers,
            "--matrix-method",
            "prod",
        ]

    def get_supported_modes(self) -> list[StressMode]:
        return [StressMode.SSE]

    def findings(self, output: str, work_dir: Path) -> tuple[LaneSignal, ...]:
        signalled = scan(output, STRESSOR_SIGNAL)
        return (*scan(output, FINDINGS), *(signalled or scan(output, FAILURE_SUMMARY)))

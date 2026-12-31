"""Ring B (live contract) test helpers -- the never-silent skip policy.

Two tiers, because a live check can need the hardware, the privileges, or both:

    python scripts/fit.py --grant sys --grant smu -- -m contract   # a probe run on this machine
    CORECYCLER_HW_PRIVILEGED=1                                     # and this process has the rights

In a probe run, a cell given grants, an absent hardware resource is a HARD FAILURE: a drift-check
that silently green-skips on the very machine meant to run it would hide a gap
(the owner's never-silent rule). Reading MSRs (CAP_SYS_RAWIO), dmidecode
(root) and the SMU mailbox (the corecycler group) additionally need privileges
a plain run does not hold, so those checks are fatal only under the second
flag and otherwise skip naming exactly what is uncovered -- a run without them
is still worth having. Without either variable every absent resource skips
with its reason.
"""

from __future__ import annotations

import os

import pytest

HW_CONTRACTS = bool(os.environ.get("CORECYCLER_GRANTS"))
HW_PRIVILEGED = os.environ.get("CORECYCLER_HW_PRIVILEGED") == "1"


def require(resource_present: bool, reason: str) -> None:
    if resource_present:
        return
    if HW_CONTRACTS:
        pytest.fail(f"hardware-contract resource absent in a probe run: {reason}")
    pytest.skip(reason)


def require_privileged(resource_present: bool, reason: str) -> None:
    """Like require, for what needs root, CAP_SYS_RAWIO or the corecycler group."""
    if resource_present:
        return
    if HW_PRIVILEGED:
        pytest.fail(f"privileged resource absent under CORECYCLER_HW_PRIVILEGED=1: {reason}")
    pytest.skip(f"{reason} [privileged tier: run as root with CORECYCLER_HW_PRIVILEGED=1]")

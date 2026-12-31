"""Tuning context utilities — BIOS version, CO snapshots, session grouping.

A "tuning context" captures the system state that determines whether two
test runs are comparable: BIOS version, CO offsets, Curve Shaper and PBO
settings.  Runs under the same context form a tuning session.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.history.db import TuningContextRecord
from corecycler.smu import pmtable
from corecycler.smu.driver import SHAPER_BAND_NAMES
from corecycler.tuner.wording import shaper_off_zero, shaper_words

if TYPE_CHECKING:
    from collections.abc import Iterable

    from corecycler.history.db import HistoryDB
    from corecycler.smu.driver import RyzenSMU

log = logging.getLogger(__name__)

BIOS_VERSION_PATH = Path("/sys/class/dmi/id/bios_version")
UNREADABLE = "unreadable: "
SHAPER = "Curve Shaper"


def read_bios_version(path: Path = BIOS_VERSION_PATH) -> str:
    """The BIOS version from DMI sysfs: '' on a machine without one, "unreadable: <reason>" when the read fails."""
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"{UNREADABLE}{exc.strerror}"


def compute_co_hash(
    offsets: dict[int, int | None],
    limits: tuple[float | None, float | None, float | None] | None = None,
    others: dict[str, float | str] | None = None,
) -> str:
    """Deterministic SHA-256 identity of CO offsets plus PBO power limits.

    None values are excluded (unknown cores don't affect identity).
    Order-independent: {0: -30, 1: -20} == {1: -20, 0: -30}.
    Power limits (PPT/TDC/EDC) are part of the stability environment, so they
    are part of the identity, and so is every other fact given.  A payload of CO
    alone and one of CO and limits alone stay byte-identical to what earlier
    versions stored, so told_apart_by_less can tell a setup stored by one.
    """
    clean = {k: v for k, v in offsets.items() if v is not None}
    have_limits = limits is not None and any(v is not None for v in limits)
    if not clean and not have_limits and not others:
        return ""
    payload_obj: object = sorted(clean.items())
    if have_limits or others:
        payload_obj = {
            "co": sorted(clean.items()),
            "limits": [None if v is None else round(v, 1) for v in limits or ()],
        }
    if others:
        payload_obj["others"] = others
    payload = json.dumps(payload_obj, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Setup:
    """What of the CPU's tuning decides whether two runs compare. None is a fact that was not read; unread names the
    cores whose CO, and the Curve Shaper, that this CPU has and could not give."""

    co: dict[int, int | None] = field(default_factory=dict)
    scalar: float | None = None
    boost: int | None = None
    limits: tuple[float | None, float | None, float | None] = (None, None, None)
    shaper: str | None = None
    unread: tuple[str, ...] = ()

    def facts(self) -> dict[str, str | None]:
        """Each fact as it is shown, by the name it is shown under."""
        ppt, tdc, edc = self.limits
        read = {f"core {core} CO": (value, "") for core, value in sorted(self.co.items())}
        read |= {"PBO scalar": (self.scalar, ""), "boost limit": (self.boost, " MHz")}
        read |= {"PPT": (ppt, " W"), "TDC": (tdc, " A"), "EDC": (edc, " A")}
        shown = {name: None if value is None else f"{value:g}{unit}" for name, (value, unit) in read.items()}
        return {**shown, SHAPER: self.shaper}


def read_setup(smu: RyzenSMU | None, num_cores: int) -> Setup:
    if smu is None or num_cores <= 0:
        return Setup(unread=("CO",))
    offsets = smu.get_all_co_offsets(num_cores)
    has_shaper = smu.commands.get_curve_shaper_cmd is not None
    bands = smu.get_curve_shaper() if has_shaper else None
    unread = sorted(core for core, value in offsets.items() if value is None) if smu.commands.has_co else []
    if unread:
        log.warning(
            "Tuning context: the CO of cores %s could not be read, so they are left out of its identity", unread
        )
    if has_shaper and bands is None:
        log.warning("Tuning context: the Curve Shaper could not be read, so this is a setup of its own")
    return Setup(
        co=offsets,
        scalar=smu.get_pbo_scalar(),
        boost=smu.get_boost_limit(),
        limits=pmtable.read_power_limits(),
        shaper=None if bands is None else shaper_off_zero(shaper_words(SHAPER_BAND_NAMES, bands)) or "0",
        unread=(*(f"core {core} CO" for core in unread), *([SHAPER] if has_shaper and bands is None else [])),
    )


def setup_change(was: Setup, now: Setup) -> tuple[str, str]:
    """What moved between two reads of the setup, and what of the first the second could not read."""
    before = {name: shown for name, shown in was.facts().items() if shown is not None}
    after = now.facts()
    moved = [
        f"{name} {shown} to {after[name]}" for name, shown in before.items() if after.get(name) not in (None, shown)
    ]
    return "; ".join(moved), ", ".join(name for name in before if after.get(name) is None)


def capture_system_context(
    smu: RyzenSMU | None = None,
    num_cores: int = 0,
    bios_path: Path = BIOS_VERSION_PATH,
) -> TuningContextRecord:
    """Snapshot the current tuning state.

    If SMU is unavailable, returns a context with BIOS version only.
    """
    return tuning_context(read_setup(smu, num_cores), bios_path)


def tuning_context(setup: Setup, bios_path: Path = BIOS_VERSION_PATH) -> TuningContextRecord:
    ppt, tdc, edc = setup.limits
    shaper = "not read" if SHAPER in setup.unread else None if setup.shaper == "0" else setup.shaper
    others = {"scalar": setup.scalar, "boost": setup.boost, "shaper": shaper}
    co_hash = compute_co_hash(
        setup.co, setup.limits, {name: value for name, value in others.items() if value is not None}
    )
    co_json = json.dumps(
        {k: v for k, v in setup.co.items() if v is not None},
        separators=(",", ":"),
    )
    return TuningContextRecord(
        bios_version=read_bios_version(bios_path),
        co_offsets_json=co_json,
        co_hash=co_hash,
        pbo_scalar=setup.scalar,
        boost_limit_mhz=setup.boost,
        notes="" if shaper is None else f"{SHAPER} {shaper}",
        ppt_limit_w=ppt,
        tdc_limit_a=tdc,
        edc_limit_a=edc,
    )


def told_apart_by_less(ctx: TuningContextRecord) -> bool:
    """Whether a stored setup's identity leaves out the PBO scalar, the boost limit and the Curve Shaper, as earlier
    versions built it, though one of the first two was read: its runs may differ in all three."""
    if ctx.pbo_scalar is None and ctx.boost_limit_mhz is None:
        return False
    try:
        offsets = {int(core): value for core, value in json.loads(ctx.co_offsets_json).items()}
    except ValueError, AttributeError:
        return False
    return ctx.co_hash == compute_co_hash(offsets, (ctx.ppt_limit_w, ctx.tdc_limit_a, ctx.edc_limit_a))


def find_or_create_context(db: HistoryDB, ctx: TuningContextRecord) -> int | None:
    """The id of the context matching (co_hash, bios_version), created when new; None when the BIOS version could
    not be read, which is no context of its own."""
    if ctx.bios_version.startswith(UNREADABLE):
        return None
    existing = db.get_context_by_hash(ctx.co_hash, ctx.bios_version)
    if existing is not None:
        return existing.id
    return db.create_context(ctx)


def detect_bios_change(db: HistoryDB, bios_path: Path = BIOS_VERSION_PATH) -> str | None:
    """The History warning about the BIOS version against the one last tested under, or None when there is none."""
    current = read_bios_version(bios_path)
    if current.startswith(UNREADABLE):
        return f"BIOS version {current}, so a change cannot be judged"
    versions = db.bios_by_last_use()
    if not versions or versions[0] == current:
        return None
    earlier = last_recorded_bios(versions)
    if earlier == current:
        return None
    if bios_change_judged(earlier, current):
        return f"BIOS changed: {earlier} -> {current}"
    if earlier:
        return f"BIOS version absent, {earlier} recorded before, so a change cannot be judged"
    return f"BIOS version {current}, none recorded before, so a change cannot be judged"


def last_recorded_bios(versions: Iterable[str]) -> str:
    """The first of the versions that was recorded; "" when none was."""
    return next(filter(None, versions), "")


def bios_change_judged(earlier: str, now: str) -> bool:
    """Whether two recorded BIOS versions show a change: never when either one is missing."""
    return bool(earlier and now) and earlier != now

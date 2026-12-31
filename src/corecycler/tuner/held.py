"""What the tool's records allow a core to hold, and whose value it is.

A write the CO journal confirmed leaves one possible value. One it never confirmed may or may not have landed, so the
value before it stays possible too. A read keeps what it agrees with; where it agrees with nothing, the value it gave
is not the tool's. Every question about who wrote a core is asked of the values left."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from corecycler.history.db import CoRead, JournalRow

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


@dataclass(frozen=True, slots=True)
class Held:
    """A value a core may hold, None before anything was seen of it, and the tool's write that put it there. One no
    write of the tool put there is the boot's own, or another program's where it `displaced` the tool's."""

    value: int | None
    wrote: JournalRow | None = None
    displaced: bool = False

    @property
    def not_ours(self) -> bool:
        """Set by the BIOS or another program. A core at 0 that no value of the tool was on is at stock instead."""
        return self.wrote is None and self.value is not None and (self.displaced or self.value != 0)


type Entry = JournalRow | CoRead
type May = tuple[Held, ...]
UNSEEN: May = (Held(None),)


def in_order(entries: Iterable[Entry]) -> list[Entry]:
    """By their moment in the boot, a write after a read of the same one; a row of a build that journaled none counts
    as later than every read."""
    return sorted(
        entries,
        key=lambda entry: (math.inf if entry.mono_ns is None else entry.mono_ns, isinstance(entry, JournalRow)),
    )


def after(may: May, entry: Entry) -> May:
    if isinstance(entry, JournalRow):
        put = Held(entry.value, entry)
        return (put,) if entry.confirmed else (*may, put)
    agreeing = tuple(held for held in may if held.value == entry.value)
    return agreeing or (Held(entry.value, displaced=any(held.wrote is not None or held.displaced for held in may)),)


def may_hold(entries: Iterable[Entry]) -> dict[int, May]:
    held: dict[int, May] = {}
    for entry in in_order(entries):
        held[entry.core_id] = after(held.get(entry.core_id, UNSEEN), entry)
    return held


def unproven(may: May, session: int) -> Held | None:
    """What the session may have left on the core that no test of it survived; of several the mildest, since a value
    that fails takes every lower one with it."""
    left = [
        held
        for held in may
        if held.wrote is not None
        and held.wrote.session_id == session
        and held.value != 0
        and (not held.wrote.survived or held.wrote.retracted)
    ]
    return max(left, key=lambda held: held.value, default=None)


def at_end(may: May, session: int) -> Held:
    """What the end of a boot is held against on the core: what the session left there unproven, where the core may
    hold that; else what it held for sure, a write nobody confirmed being no proof that the value changed."""
    return unproven(may, session) or may[0]


def last_written(rows: Iterable[JournalRow], now: Mapping[int, int | None]) -> dict[int, int]:
    """What the tool last put on each core. Of the writes nobody confirmed and the value before them, the core's
    present value decides, since the tool can die between a write and its confirmation; where it settles none, the
    confirmed one stands."""
    last: dict[int, int] = {}
    for core, may in may_hold(rows).items():
        there = next((held for held in may if held.wrote is not None and held.value == now.get(core)), may[0])
        if there.wrote is not None:
            last[core] = there.wrote.value
    return last


def boot_values(entries: Iterable[Entry], first_writes: Mapping[int, int]) -> dict[int, int]:
    """What each core booted with: the first value read on it, where the tool had not written it before."""
    first: dict[int, Entry] = {}
    for entry in in_order(entries):
        first.setdefault(entry.core_id, entry)
    return {
        core: entry.value
        for core, entry in first.items()
        if isinstance(entry, CoRead) and entry.mono_ns < first_writes.get(core, math.inf)
    }


def charge(entries: Iterable[Entry], core: int, logged_ns: int, window_s: int) -> Held | None:
    """What a record logged at a moment is charged to: the last value other than 0 the core held in the window before
    it, since a check can be logged that much late, or 0 where it held none. A write of 0 that nobody confirmed takes
    nothing back. None where a write in the window leaves the value open, and where nothing in it settles a value left
    open at its start. A core first read before the tool wrote it held that value since its boot."""
    start = logged_ns - window_s * 1_000_000_000
    of_core = [entry for entry in in_order(entries) if entry.core_id == core and entry.mono_ns is not None]
    if of_core and isinstance(of_core[0], CoRead):
        of_core[0] = replace(of_core[0], mono_ns=0)
    may = UNSEEN
    moments = [may]
    for entry in of_core:
        if entry.mono_ns <= logged_ns:
            may = after(may, entry)
            moments = [may] if entry.mono_ns <= start else [*moments, may]
    if moments[0] is UNSEEN:
        return None
    charged: Held | None = Held(0)
    for index, may in enumerate(moments):
        values = {held.value for held in may}
        if values <= {0, 0 if charged is None else charged.value}:
            continue
        if len(values) == 1:
            charged = next((held for held in may if held.wrote is not None), may[0])
        elif index:
            return None
        else:
            charged = None
    return charged

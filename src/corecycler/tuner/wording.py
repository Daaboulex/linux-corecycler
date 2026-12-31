from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from corecycler.tuner.machine.types import Bands

NO_SHAPER = "none on this generation"
ZERO_BAND = "0/0/0"
ABSENT = "absent"
MOVES_NAMED = 3

FACT_NAMES = {
    "app": "tuner version",
    "bios": "BIOS",
    "curve_shaper": "Curve Shaper",
    "kernel": "kernel",
    "memory_clocks": "memory clocks",
    "microcode": "microcode",
    "pbo": "PBO",
    "pm_table": "PM table",
    "python": "Python",
    "qt": "Qt",
    "ryzen_smu": "ryzen_smu",
    "smu_firmware": "SMU firmware",
    "stress_tools": "stress programs",
    "topology": "core layout",
    "vcache": "V-Cache mode",
    "zenpower": "zenpower",
}
POWER_NAMES = {"platform profile": "power profile"}
ON_OFF = {"1": "on", "0": "off"}
UNREADABLE = "unreadable"
READ_AT_LAST = "(unreadable until now)"


def core_span(cores: Iterable[int]) -> str:
    runs: list[list[int]] = []
    for core in sorted(cores):
        if runs and core == runs[-1][-1] + 1:
            runs[-1].append(core)
        else:
            runs.append([core])
    return ", ".join(f"{run[0]} to {run[-1]}" if len(run) >= MOVES_NAMED else ", ".join(map(str, run)) for run in runs)


def value_span(values: Iterable[int]) -> str:
    high, low = max(values), min(values)
    return str(high) if high == low else f"{high} to {low}"


def final_line(kept: tuple[tuple[int, int], ...], tested: tuple[tuple[int, int], ...]) -> str:
    """What a finished session leaves on its cores, and the values that passed where the safety margin moved them."""
    final, passed = (", ".join(f"{core}: {value}" for core, value in each) for each in (kept, tested))
    return f"final values {final}" + ("" if kept == tested else f"; passed at {passed}")


def tuned_cores(tuned: int, selected: int) -> str:
    if tuned < selected:
        return f"{tuned} of the {selected} tuned cores"
    return "the tuned core" if selected == 1 else f"the {selected} tuned cores"


def held_line(held: tuple[tuple[int, int], ...]) -> str:
    cores, values = [core for core, _ in held], [value for _, value in held]
    if len(cores) == 1:
        return f"Core {cores[0]} is not tuned and keeps its CO ({value_span(values)})."
    return f"Cores {core_span(cores)} are not tuned and keep their CO ({value_span(values)})."


def tuned_moved_line(cores: tuple[int, ...], rewritten: bool) -> str:
    noun = "core" if len(cores) == 1 else "cores"
    first = f"The first CO read on tuned {noun} {core_span(cores)} in this boot is not the recorded one"
    return f"{first}; the tuner wrote its values again." if rewritten else f"{first}."


def _value(value: int | None) -> str:
    return "unread" if value is None else str(value)


def co_moves(moves: tuple[tuple[int, int | None, int | None], ...]) -> str:
    if len(moves) > MOVES_NAMED:
        return f"{len(moves)} cores"
    return ", ".join(f"core {core} {_value(was)} to {_value(now)}" for core, was, now in moves)


def _first_difference(was: str, now: str) -> tuple[str, str]:
    pairs = zip(was.split(), now.split(), strict=False)
    return next(((a, b) for a, b in pairs if a != b), (was, now))


def _only_read_at_last(was: str, now: str) -> bool:
    """Whether parts that could not be read before are all that differs."""
    if was.count(UNREADABLE) <= now.count(UNREADABLE):
        return False
    read_before = re.split(f"{UNREADABLE}(?:: [^;]*)?", was)
    return re.fullmatch(".*".join(map(re.escape, read_before)), now) is not None


def _fact(name: str, was: str, now: str) -> str:
    if _only_read_at_last(was, now):
        return f"{FACT_NAMES.get(name, name)} {READ_AT_LAST}"
    if name == "bios":
        old, new = _first_difference(was, now)
        return f"BIOS {old} to {new}"
    if name == "kernel":
        old, new = was.split()[0], now.split()[0]
        return "kernel rebuilt" if old == new else f"kernel {old} to {new}"
    return FACT_NAMES.get(name, name)


def theirs_line(outside: tuple[tuple[int, int, int], ...]) -> str:
    """The cores another program wrote, each with the value it reads and the one that stood there before."""
    cores = ", ".join(f"core {core} ({reads}, was {was})" for core, was, reads in outside)
    values = "value" if len(outside) == 1 else "values"
    return f"Another program wrote {cores}; the tuner writes its own {values} again."


def not_left_line(found: tuple[tuple[int, int], ...]) -> str:
    """The cores a validation would write over a value its session did not leave on them, each with what it reads."""
    cores = ", ".join(f"core {core} ({reads})" for core, reads in found)
    return f"CO this session did not leave on {cores}; Validate replaces it with its own values."


def unread_facts(was: tuple[tuple[str, str], ...], now: tuple[tuple[str, str], ...]) -> list[str]:
    """The facts with more parts unreadable now than before: a part no CPU of this kind gives reads so every time."""
    before = dict(was)
    return [
        FACT_NAMES.get(name, name)
        for name, value in sorted(now)
        if value.count(UNREADABLE) > before.get(name, "").count(UNREADABLE)
    ]


def fact_moves(was: tuple[tuple[str, str], ...], now: tuple[tuple[str, str], ...]) -> list[str]:
    before, after = dict(was), dict(now)
    return [
        _fact(name, before.get(name, ABSENT), after.get(name, ABSENT))
        for name in sorted(before.keys() | after.keys())
        if before.get(name) != after.get(name)
    ]


def _power(name: str, was: str, now: str) -> str:
    if name == "scaling maximum MHz":
        return f"max clock {was} to {now} MHz"
    if name == "boost":
        was, now = ON_OFF.get(was, was), ON_OFF.get(now, now)
    return f"{POWER_NAMES.get(name, name)} {was} to {now}"


def power_moves(was: tuple[tuple[str, str], ...], now: tuple[tuple[str, str], ...]) -> list[str]:
    before, after = dict(was), dict(now)
    return [
        _power(name, before.get(name, ABSENT), after.get(name, ABSENT))
        for name in sorted(before.keys() | after.keys())
        if before.get(name) != after.get(name)
    ]


def shaper_words(names: tuple[str, ...], bands: tuple[tuple[int, int, int], ...]) -> str:
    return ", ".join(f"{name} {'/'.join(map(str, margins))}" for name, margins in zip(names, bands, strict=True))


def table_words(table: Bands) -> str:
    return shaper_words(tuple(name for name, _ in table), tuple(points for _, points in table))


def shaper_table(fact: str | None) -> tuple[tuple[int, ...], ...]:
    """The margins a recorded Curve Shaper fact names, band by band; none for a fact that names no table."""
    return tuple(tuple(map(int, margins)) for margins in re.findall(r"(-?\d+)/(-?\d+)/(-?\d+)", fact or ""))


def shaper_off_zero(fact: str | None) -> str:
    if fact is None or fact == NO_SHAPER:
        return ""
    return ", ".join(band for band in fact.split(", ") if band.rpartition(" ")[2] != ZERO_BAND)


def shaper_at_zero(fact: str | None) -> bool:
    return fact is not None and not shaper_off_zero(fact)

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

NO_SHAPER = "none on this generation"
ZERO_BAND = "0/0/0"
ABSENT = "absent"
MOVES_NAMED = 3

FACT_NAMES = {
    "app": "tuner version",
    "curve_shaper": "Curve Shaper",
    "microcode": "microcode",
    "pbo": "PBO",
    "ryzen_smu": "ryzen_smu",
    "smu_firmware": "SMU firmware",
    "topology": "core layout",
    "vcache": "V-Cache mode",
}
POWER_NAMES = {"platform profile": "power profile"}
ON_OFF = {"1": "on", "0": "off"}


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


def tuned_cores(tuned: int, selected: int) -> str:
    if tuned < selected:
        return f"{tuned} of the {selected} tuned cores"
    return "the tuned core" if selected == 1 else f"the {selected} tuned cores"


def held_line(held: tuple[tuple[int, int], ...]) -> str:
    cores, values = [core for core, _ in held], [value for _, value in held]
    if len(cores) == 1:
        return f"Core {cores[0]} is not tuned and keeps its CO ({value_span(values)})."
    return f"Cores {core_span(cores)} are not tuned and keep their CO ({value_span(values)})."


def _value(value: int | None) -> str:
    return "unread" if value is None else str(value)


def co_moves(moves: tuple[tuple[int, int | None, int | None], ...]) -> str:
    if len(moves) > MOVES_NAMED:
        return f"{len(moves)} cores"
    return ", ".join(f"core {core} {_value(was)} to {_value(now)}" for core, was, now in moves)


def _first_difference(was: str, now: str) -> tuple[str, str]:
    pairs = zip(was.split(), now.split(), strict=False)
    return next(((a, b) for a, b in pairs if a != b), (was, now))


def _fact(name: str, was: str, now: str) -> str:
    if name == "bios":
        old, new = _first_difference(was, now)
        return f"BIOS {old} to {new}"
    if name == "kernel":
        old, new = was.split()[0], now.split()[0]
        return "kernel rebuilt" if old == new else f"kernel {old} to {new}"
    return FACT_NAMES.get(name, name)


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


def shaper_off_zero(fact: str | None) -> str:
    if fact is None or fact == NO_SHAPER:
        return ""
    return ", ".join(band for band in fact.split(", ") if band.rpartition(" ")[2] != ZERO_BAND)

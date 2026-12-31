"""Compare memory profiles from record files alone: what was measured, what earns no credit, and why.

Nothing here reads a machine or changes one. A record is one JSON object: an inventory, a plan stating what counts,
or one run of one profile on one boot. A profile is credited only when every run given for it is creditable. The gain
is the mean over confirmation blocks, each pairing one baseline boot with one candidate boot, and it counts when the
lower end of its one-sided 95 % interval lies above the gain the plan asks for (Student's t over blocks; beyond 30
blocks the factor of 30, the wider one). The reasons are in docs/decision-memory-compare.md.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass

SCHEMA = 1
MAX_RECORD_BYTES = 1024 * 1024
MAX_SAMPLES = 100_000
MAX_TEXT = 200
MAX_NUMBER = 1e12
CHECKSUMS = ("ok", "mismatch", "not checked")
STUDENT_T_95_BY_FREEDOM = (
    "6.314 2.920 2.353 2.132 2.015 1.943 1.895 1.860 1.833 1.812 "
    "1.796 1.782 1.771 1.761 1.753 1.746 1.740 1.734 1.729 1.725 "
    "1.721 1.717 1.714 1.711 1.708 1.706 1.703 1.701 1.699 1.697"
)
ONE_SIDED_95 = tuple(float(factor) for factor in STUDENT_T_95_BY_FREEDOM.split())
NO_CHANGE = "No change applied."


class Unread(Exception):
    """Why a text is not a record."""


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and -MAX_NUMBER <= value <= MAX_NUMBER


def _whole(value: object, least: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and least <= value <= MAX_NUMBER


def _text(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_TEXT and value.isprintable()


def _settings(value: object) -> bool:
    return (
        isinstance(value, dict)
        and bool(value)
        and all(_text(key) and (_text(item) or _number(item)) for key, item in value.items())
    )


def _samples(value: object) -> bool:
    return isinstance(value, dict) and all(
        _text(key) and isinstance(item, list) and 0 < len(item) <= MAX_SAMPLES and all(map(_number, item))
        for key, item in value.items()
    )


MODULE_NUMBERS = ("size_gb", "ranks", "base_speed_mt", "configured_speed_mt")


def _module(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"slot", "part", *MODULE_NUMBERS}
        and _text(value["slot"])
        and _text(value["part"])
        and all(value[key] is None or _number(value[key]) for key in MODULE_NUMBERS)
    )


def _modules(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(map(_module, value))


def _clocks(value: object) -> bool:
    return isinstance(value, dict) and all(_text(key) and _number(item) for key, item in value.items())


def _spec(value: object) -> bool:
    return value is None or (
        isinstance(value, dict)
        and set(value) == {"speed_mt", "applies_to", "source"}
        and _number(value["speed_mt"])
        and _text(value["applies_to"])
        and _text(value["source"])
    )


def _measure(value: object, limit: str) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"metric", "higher_is_better", limit}
        and _text(value["metric"])
        and isinstance(value["higher_is_better"], bool)
        and _number(value[limit])
        and value[limit] >= 0
    )


def _primary(value: object) -> bool:
    return _measure(value, "useful_gain_percent")


def _guardrails(value: object) -> bool:
    return isinstance(value, list) and all(_measure(item, "tolerated_loss_percent") for item in value)


def _checksums(value: object) -> bool:
    return isinstance(value, dict) and all(_text(slot) and state in CHECKSUMS for slot, state in value.items())


def _flags(value: object) -> bool:
    return isinstance(value, dict) and all(_text(key) and isinstance(item, bool) for key, item in value.items())


def _texts(value: object) -> bool:
    return isinstance(value, list) and all(map(_text, value))


FIELDS = {
    "inventory": {
        "board": (_text, "a short text"),
        "bios": (_text, "a short text"),
        "cpu": (_text, "a short text"),
        "modules": (_modules, "a list of modules"),
        "clocks_mhz": (_clocks, "a mapping of clocks to MHz"),
        "cpu_memory_spec": (_spec, "null or a speed with what it applies to and its source"),
    },
    "plan": {
        "baseline": (_text, "a short text"),
        "candidate": (_text, "a short text"),
        "primary": (_primary, "a metric with its useful gain"),
        "guardrails": (_guardrails, "a list of metrics with their tolerated loss"),
        "minimum_blocks": (lambda value: _whole(value, 2), "a whole number from 2"),
    },
    "run": {
        "origin": (lambda value: value in ("measured", "synthetic"), "measured or synthetic"),
        "context": (_settings, "a mapping of what was held fixed"),
        "profile": (_text, "a short text"),
        "requested": (_settings, "a mapping of settings"),
        "observed": (lambda value: value is None or _settings(value), "null or a mapping of settings"),
        "spd_checksums": (_checksums, "a mapping of slots to ok, mismatch or not checked"),
        "boot": (lambda value: value is None or _text(value), "null or a boot id"),
        "phase": (lambda value: value in ("discovery", "confirmation"), "discovery or confirmation"),
        "block": (lambda value: _whole(value, 1), "a block number from 1"),
        "completed": (lambda value: isinstance(value, bool), "true or false"),
        "error_sources": (_flags, "a mapping of error sources to whether each was read"),
        "errors": (_texts, "a list of short texts"),
        "metrics": (_samples, "a mapping of metrics to their samples"),
    },
}


def _no_repeats(pairs: list[tuple[str, object]]) -> dict:
    found: dict = {}
    for key, value in pairs:
        if key in found:
            raise Unread(f"{key} is given twice")
        found[key] = value
    return found


def parse(text: str) -> dict:
    """One validated record; Unread says why a text is not one."""
    try:
        record = json.loads(text, object_pairs_hook=_no_repeats)
    except RecursionError:
        raise Unread("nested too deep") from None
    except ValueError as exc:
        raise Unread(f"not JSON: {exc}") from exc
    if not isinstance(record, dict):
        raise Unread("not a JSON object")
    if not _whole(record.get("schema"), SCHEMA) or record["schema"] != SCHEMA:
        raise Unread(f"schema is not {SCHEMA}")
    fields = FIELDS.get(record["record"]) if isinstance(record.get("record"), str) else None
    if fields is None:
        raise Unread("record is not inventory, plan or run")
    unknown = sorted(set(record) - set(fields) - {"schema", "record"})
    if unknown:
        raise Unread(f"unknown field {unknown[0]}")
    for key, (fits, what) in fields.items():
        if key not in record:
            raise Unread(f"{key} is missing")
        if not fits(record[key]):
            raise Unread(f"{key} is not {what}")
    if record["record"] == "plan" and record["baseline"] == record["candidate"]:
        raise Unread("baseline and candidate are one profile")
    return record


def _shown(value: object, unit: str = "") -> str:
    return "unknown" if value is None else f"{value:g}{unit}"


def inventory_lines(found: dict) -> list[str]:
    lines = [f"Inventory: {found['board']}, BIOS {found['bios']}, {found['cpu']}"]
    lines += [
        f"  {module['slot']}: {module['part']}, {_shown(module['size_gb'], ' GB')}, ranks {_shown(module['ranks'])},"
        f" base {_shown(module['base_speed_mt'], ' MT/s')}, configured {_shown(module['configured_speed_mt'], ' MT/s')}"
        for module in found["modules"]
    ]
    if found["clocks_mhz"]:
        lines.append("  Clocks: " + ", ".join(f"{name} {mhz:g} MHz" for name, mhz in found["clocks_mhz"].items()))
    configured = [module["configured_speed_mt"] for module in found["modules"]]
    spec = found["cpu_memory_spec"]
    if spec is None:
        lines.append("  CPU memory specification: not given")
    elif None in configured:
        lines.append("  CPU memory specification: not compared, a configured speed is unknown")
    elif max(configured) > spec["speed_mt"]:
        lines.append(
            f"  Above the CPU specification: configured {max(configured):g} MT/s, specified up to"
            f" {spec['speed_mt']:g} MT/s for {spec['applies_to']} ({spec['source']})"
        )
    else:
        lines.append(f"  Within the CPU specification of {spec['speed_mt']:g} MT/s for {spec['applies_to']}")
    return lines


def not_creditable(run: dict) -> list[str]:
    """Why one run earns its profile no credit; empty when it does."""
    reasons: list[str] = []
    if run["origin"] == "synthetic":
        reasons.append("synthetic, nothing was measured")
    if not run["spd_checksums"]:
        reasons.append("no SPD checksum given")
    for slot, state in run["spd_checksums"].items():
        if state == "mismatch":
            reasons.append(f"SPD checksum mismatch at {slot}, the read and the module not told apart")
        elif state != "ok":
            reasons.append(f"SPD checksum {state} at {slot}")
    if run["boot"] is None:
        return [*reasons, "no boot returned, unresolved"]
    if run["observed"] is None:
        reasons.append("active settings not observed")
    else:
        others = [
            f"{key} {run['observed'].get(key, 'not observed')}, requested {asked}"
            for key, asked in run["requested"].items()
            if run["observed"].get(key) != asked
        ]
        if others:
            reasons.append(f"firmware trained other settings than requested ({'; '.join(others)})")
    if not run["completed"]:
        reasons.append("the run did not complete")
    if not run["error_sources"]:
        reasons.append("no error source given")
    reasons += [f"error source not read: {name}" for name, read in run["error_sources"].items() if not read]
    reasons += [f"error reported: {error}" for error in run["errors"]]
    return reasons


def _named(run: dict) -> str:
    return f"{run['profile']} block {run['block']} ({run['phase']})"


def _difference(one: dict, other: dict) -> str:
    """The first entry two mappings do not share, with both values; empty when they are equal."""
    return next(
        (
            f"{key} differs: {one.get(key, 'not given')} and {other.get(key, 'not given')}"
            for key in sorted(set(one) | set(other))
            if one.get(key) != other.get(key)
        ),
        "",
    )


def contradiction(runs: list[dict]) -> str:
    """What two of the runs say that cannot both hold; empty when nothing."""
    boots: dict[str, dict] = {}
    places: set[tuple[str, str, int]] = set()
    asked: dict[str, dict] = {}
    for run in runs:
        place = (run["profile"], run["phase"], run["block"])
        if place in places:
            return f"{_named(run)} is given twice"
        places.add(place)
        first = asked.setdefault(run["profile"], run)
        gap = _difference(first["requested"], run["requested"])
        if gap:
            return f"{_named(first)} and {_named(run)} did not request the same settings ({gap})"
        if run["boot"] is None:
            continue
        if run["boot"] in boots:
            return f"boot {run['boot']} is named by {_named(boots[run['boot']])} and {_named(run)}"
        boots[run["boot"]] = run
    return ""


@dataclass(frozen=True, slots=True)
class Interval:
    blocks: int
    mean: float
    margin: float

    @property
    def low(self) -> float:
        return self.mean - self.margin

    @property
    def high(self) -> float:
        return self.mean + self.margin


def interval(gains: list[float]) -> Interval:
    """The mean of two or more per-block gains with the one-sided 95 % margin of that mean."""
    count = len(gains)
    mean = sum(gains) / count
    spread = math.sqrt(sum((gain - mean) ** 2 for gain in gains) / (count - 1))
    factor = ONE_SIDED_95[min(count - 1, len(ONE_SIDED_95)) - 1]
    return Interval(count, mean, factor * spread / math.sqrt(count))


def _gains(pairs: list[tuple[dict, dict]], measure: dict) -> list[float] | str:
    metric = measure["metric"]
    gains = []
    for base, candidate in pairs:
        for run in (base, candidate):
            if metric not in run["metrics"]:
                return f"{metric} is missing in {_named(run)}"
        before = sum(base["metrics"][metric]) / len(base["metrics"][metric])
        after = sum(candidate["metrics"][metric]) / len(candidate["metrics"][metric])
        if before <= 0:
            return f"{metric} of {_named(base)} is not above 0"
        change = (after - before) / before * 100
        gains.append(change if measure["higher_is_better"] else -change)
    return gains


def _context_gap(runs: list[dict]) -> str:
    return next(filter(None, (_difference(runs[0]["context"], run["context"]) for run in runs[1:])), "")


def _pairs(runs: list[dict], base_name: str, name: str) -> list[tuple[dict, dict]]:
    confirmed = {(run["profile"], run["block"]): run for run in runs if run["phase"] == "confirmation"}
    blocks = sorted({block for _, block in confirmed})
    return [
        (confirmed[base_name, block], confirmed[name, block])
        for block in blocks
        if (base_name, block) in confirmed and (name, block) in confirmed
    ]


def _judged(plan: dict, runs: list[dict]) -> tuple[list[str], str]:
    base_name, name = plan["baseline"], plan["candidate"]
    kept = f"{base_name} is kept."
    clash = contradiction(runs)
    if clash:
        return [], f"incomplete: {clash}. {kept}"
    mine = [run for run in runs if run["profile"] in (base_name, name)]
    for who, opens in ((name, f"no credit for {name}"), (base_name, "incomplete: the baseline")):
        for run in mine:
            reasons = not_creditable(run)
            if reasons and run["profile"] == who:
                return [], f"{opens}: {_named(run)}: {'; '.join(reasons)}. {kept}"
    if {run["profile"] for run in mine} != {base_name, name}:
        return [], f"incomplete: runs of both {base_name} and {name} are needed. {kept}"
    wanted = {run["profile"]: run["requested"] for run in mine}
    if wanted[base_name] == wanted[name]:
        return [], f"incomplete: {base_name} and {name} requested the same settings. {kept}"
    gap = _context_gap(mine)
    if gap:
        return [], f"incomplete: {base_name} and {name} were not measured in one context ({gap}). {kept}"
    pairs = _pairs(mine, base_name, name)
    if len(pairs) < plan["minimum_blocks"]:
        return [], (
            f"insufficient independent evidence: {len(pairs)} of {plan['minimum_blocks']} confirmation blocks"
            f" hold a boot of {base_name} and a boot of {name}. {kept}"
        )
    primary = plan["primary"]
    gains = _gains(pairs, primary)
    if isinstance(gains, str):
        return [], f"incomplete: {gains}. {kept}"
    gain = interval(gains)
    asked = primary["useful_gain_percent"]
    lines = [
        "Scope: " + ", ".join(f"{key} {value}" for key, value in mine[0]["context"].items()),
        f"{name} against {base_name} on {primary['metric']}, {gain.blocks} paired confirmation blocks:"
        f" gain {gain.mean:+.1f} %, at least {gain.low:+.1f} % at 95 % one-sided, asked for more than {asked:.1f} %",
    ]
    for guardrail in plan["guardrails"]:
        guarded = _gains(pairs, guardrail)
        if isinstance(guarded, str):
            return lines, f"incomplete: {guarded}. {kept}"
        loss = interval([-change for change in guarded])
        tolerated = guardrail["tolerated_loss_percent"]
        lines.append(
            f"Guardrail {guardrail['metric']}: loss {loss.mean:+.1f} %, at most {loss.high:+.1f} % at 95 % one-sided,"
            f" tolerated {tolerated:.1f} %"
        )
        if loss.high > tolerated:
            return lines, f"no credit for {name}: guardrail regression on {guardrail['metric']}. {kept}"
    if gain.high < 0:
        return lines, f"{name} measured worse than {base_name}. {kept}"
    if gain.low <= 0:
        return lines, f"tie: the gain is inside the measured noise. {kept}"
    if gain.low <= asked:
        return lines, f"gain not shown to be more than asked. {kept}"
    return lines, (
        f"{name} measured better than {base_name}: best observed among the eligible profiles for this workload,"
        " in this scope only."
    )


def report(records: list[dict], unread: list[str]) -> list[str]:
    """The lines to show for the records read and the files that were not."""
    lines = [f"Not read: {said}" for said in unread]
    for found in records:
        if found["record"] == "inventory":
            lines += inventory_lines(found)
    runs = [found for found in records if found["record"] == "run"]
    plans = [found for found in records if found["record"] == "plan"]
    for run in runs:
        reasons = not_creditable(run)
        if reasons:
            lines.append(f"Run {_named(run)}: no credit: {'; '.join(reasons)}")
    if unread:
        result = "incomplete: a file was not read."
    elif not runs:
        result = "no ranked result: no runs given."
    elif len(plans) != 1:
        result = f"no ranked result: {len(plans)} plans given, one is needed."
    else:
        compared, result = _judged(plans[0], runs)
        lines += compared
    return [*lines, f"Result: {result} {NO_CHANGE}"]
